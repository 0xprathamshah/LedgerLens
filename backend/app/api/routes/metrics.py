"""Observability: cost per invoice, queue depth, Prometheus (PROJECT.md §11).

The cost figure is the one that changes behaviour. An invoice-automation system
that costs more per invoice than the clerk it replaces is a failed project, and
that only becomes obvious if someone is looking — so `llm_call_log` is aggregated
here and surfaced in the admin UI rather than left as a table nobody queries.

Failed calls are counted in the cost. A retry that burned tokens and returned
nothing still appeared on the bill, and excluding it would make the dashboard
flatter to look at and wrong.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest
from sqlalchemy import func, select

from app.api.deps import AdminDep, CurrentUserDep, SessionDep
from app.api.schemas import CostSummaryOut, QueueDepthOut
from app.db.enums import InvoiceStatus, JobStatus
from app.db.models import CircuitBreakerState, Invoice, Job, LLMCallLog, ReviewTask
from app.db.session import session_scope

router = APIRouter(tags=["metrics"])


@router.get("/metrics/cost", response_model=CostSummaryOut)
async def cost_summary(
    session: SessionDep,
    _user: CurrentUserDep,
    days: Annotated[int, Query(ge=1, le=365)] = 30,
) -> CostSummaryOut:
    """Cost per invoice over a rolling window."""
    since = datetime.now(UTC) - timedelta(days=days)

    totals = (
        await session.execute(
            select(
                func.count(LLMCallLog.id),
                func.coalesce(func.sum(LLMCallLog.prompt_tokens), 0),
                func.coalesce(func.sum(LLMCallLog.completion_tokens), 0),
                func.coalesce(func.sum(LLMCallLog.cost_usd), 0),
            ).where(LLMCallLog.created_at >= since)
        )
    ).one()
    call_count, prompt_tokens, completion_tokens, total_cost = totals

    invoice_count = (
        await session.execute(
            select(func.count(Invoice.id)).where(
                Invoice.created_at >= since,
                Invoice.status.not_in([InvoiceStatus.EXTRACTED]),
            )
        )
    ).scalar_one()

    by_model = [
        {
            "model": model,
            "calls": calls,
            "cost_usd": str(Decimal(str(cost or 0))),
            "prompt_tokens": int(prompt or 0),
            "success_rate": round(float(successes or 0) / calls, 4) if calls else 0.0,
        }
        for model, calls, cost, prompt, successes in (
            await session.execute(
                select(
                    LLMCallLog.model,
                    func.count(LLMCallLog.id),
                    func.coalesce(func.sum(LLMCallLog.cost_usd), 0),
                    func.coalesce(func.sum(LLMCallLog.prompt_tokens), 0),
                    func.count(LLMCallLog.id).filter(LLMCallLog.success.is_(True)),
                )
                .where(LLMCallLog.created_at >= since)
                .group_by(LLMCallLog.model)
            )
        ).all()
    ]

    by_purpose = [
        {
            "purpose": str(purpose),
            "calls": calls,
            "cost_usd": str(Decimal(str(cost or 0))),
        }
        for purpose, calls, cost in (
            await session.execute(
                select(
                    LLMCallLog.purpose,
                    func.count(LLMCallLog.id),
                    func.coalesce(func.sum(LLMCallLog.cost_usd), 0),
                )
                .where(LLMCallLog.created_at >= since)
                .group_by(LLMCallLog.purpose)
            )
        ).all()
    ]

    cost = Decimal(str(total_cost or 0))
    per_invoice = (cost / invoice_count) if invoice_count else Decimal("0")

    return CostSummaryOut(
        window_days=days,
        invoices_processed=invoice_count,
        llm_calls=call_count,
        prompt_tokens=int(prompt_tokens or 0),
        completion_tokens=int(completion_tokens or 0),
        total_cost_usd=f"{cost:.6f}",
        cost_per_invoice_usd=f"{per_invoice:.6f}",
        by_model=by_model,
        by_purpose=by_purpose,
    )


@router.get("/metrics/queue", response_model=QueueDepthOut)
async def queue_depth(session: SessionDep, _user: CurrentUserDep) -> QueueDepthOut:
    """Queue depth and the age of the oldest waiting job.

    Oldest-queued-age is the number that actually signals trouble: depth alone
    looks identical whether the queue is draining quickly or not at all.
    """
    by_status = {
        str(status): count
        for status, count in (
            await session.execute(
                select(Job.status, func.count(Job.id)).group_by(Job.status)
            )
        ).all()
    }

    by_type = {
        str(job_type): count
        for job_type, count in (
            await session.execute(
                select(Job.job_type, func.count(Job.id))
                .where(Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]))
                .group_by(Job.job_type)
            )
        ).all()
    }

    oldest = (
        await session.execute(
            select(func.min(Job.run_at)).where(Job.status == JobStatus.QUEUED)
        )
    ).scalar_one_or_none()

    age = None
    if oldest is not None:
        if oldest.tzinfo is None:
            oldest = oldest.replace(tzinfo=UTC)
        age = max((datetime.now(UTC) - oldest).total_seconds(), 0.0)

    return QueueDepthOut(by_status=by_status, by_type=by_type, oldest_queued_seconds=age)


@router.get("/metrics")
async def prometheus_metrics(_admin: AdminDep) -> Response:
    """Prometheus exposition.

    Authenticated: queue depth, cost and breaker state describe the internals of
    a financial system and are not for anonymous callers. A scraper authenticates
    with a service account like any other client.

    A fresh registry per scrape keeps this stateless — the alternative is
    process-global gauges that go stale in a worker that is not serving traffic.
    """
    registry = CollectorRegistry()

    queue_gauge = Gauge(
        "ledgerlens_queue_jobs", "Jobs by status", ["status"], registry=registry
    )
    invoice_gauge = Gauge(
        "ledgerlens_invoices", "Invoices by status", ["status"], registry=registry
    )
    review_gauge = Gauge(
        "ledgerlens_review_open", "Open review tasks by reason", ["reason"], registry=registry
    )
    circuit_gauge = Gauge(
        "ledgerlens_circuit_open",
        "1 when a model's breaker is not closed",
        ["model", "state"],
        registry=registry,
    )
    cost_gauge = Gauge(
        "ledgerlens_llm_cost_usd_24h", "LLM spend in the last 24h", registry=registry
    )

    async with session_scope() as session:
        for status, count in (
            await session.execute(select(Job.status, func.count(Job.id)).group_by(Job.status))
        ).all():
            queue_gauge.labels(status=str(status)).set(count)

        for status, count in (
            await session.execute(
                select(Invoice.status, func.count(Invoice.id)).group_by(Invoice.status)
            )
        ).all():
            invoice_gauge.labels(status=str(status)).set(count)

        for reason, count in (
            await session.execute(
                select(ReviewTask.reason_code, func.count(ReviewTask.id))
                .where(ReviewTask.status.in_(["open", "in_progress"]))
                .group_by(ReviewTask.reason_code)
            )
        ).all():
            review_gauge.labels(reason=str(reason)).set(count)

        for row in (await session.execute(select(CircuitBreakerState))).scalars():
            circuit_gauge.labels(model=row.model, state=str(row.state)).set(
                0 if str(row.state) == "closed" else 1
            )

        spend = (
            await session.execute(
                select(func.coalesce(func.sum(LLMCallLog.cost_usd), 0)).where(
                    LLMCallLog.created_at >= datetime.now(UTC) - timedelta(hours=24)
                )
            )
        ).scalar_one()
        cost_gauge.set(float(spend or 0))

    return Response(content=generate_latest(registry), media_type=CONTENT_TYPE_LATEST)


@router.get("/metrics/dead-letter")
async def dead_letter(
    session: SessionDep, _admin: AdminDep, limit: Annotated[int, Query(ge=1, le=200)] = 50
) -> list[dict[str, Any]]:
    """Jobs that exhausted their attempts — the operator's first stop."""
    rows = (
        await session.execute(
            select(Job)
            .where(Job.status.in_([JobStatus.DEAD_LETTER, JobStatus.FAILED]))
            .order_by(Job.updated_at.desc())
            .limit(limit)
        )
    ).scalars()

    return [
        {
            "id": str(job.id),
            "job_type": str(job.job_type),
            "status": str(job.status),
            "attempts": job.attempts,
            "max_attempts": job.max_attempts,
            "payload": job.payload,
            "last_error": job.last_error,
            "updated_at": job.updated_at.isoformat(),
        }
        for job in rows
    ]

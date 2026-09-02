"""Human Review queue (PROJECT.md §1 stages 9–10).

The queue is deliberately thin: it lists what needs a decision and records the
decision. The actual corrections happen through the invoice endpoints, so there
is exactly one code path that edits an invoice and exactly one that writes the
learning signal — a second, review-specific edit path would drift from it.

Listing is denormalised on purpose. A reviewer scanning fifty rows needs vendor,
number and amount visible at a glance, and issuing fifty follow-up queries to
render one screen is how a review queue becomes unusable.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.deps import ApproverDep, CurrentUserDep, SessionDep
from app.api.schemas import ResolveReviewRequest, ReviewTaskOut
from app.core import audit
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.enums import InvoiceStatus, ReviewStatus
from app.db.models import Document, Invoice, ReviewTask
from app.pipeline import stages

log = get_logger(__name__)

router = APIRouter(prefix="/review", tags=["review"])

_OPEN_STATES = [ReviewStatus.OPEN, ReviewStatus.IN_PROGRESS]


@router.get("", response_model=list[ReviewTaskOut])
async def list_review_tasks(
    session: SessionDep,
    _user: CurrentUserDep,
    status: Annotated[str, Query()] = "open",
    reason_code: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[ReviewTaskOut]:
    query = (
        select(ReviewTask, Invoice, Document.filename)
        .join(Invoice, Invoice.id == ReviewTask.invoice_id)
        .join(Document, Document.id == Invoice.document_id)
        .order_by(ReviewTask.created_at.desc())
        .limit(limit)
        .offset(offset)
    )

    if status == "open":
        query = query.where(ReviewTask.status.in_(_OPEN_STATES))
    elif status != "all":
        query = query.where(ReviewTask.status == status)

    if reason_code:
        query = query.where(ReviewTask.reason_code == reason_code)

    return [
        _to_out(task, invoice, filename)
        for task, invoice, filename in (await session.execute(query)).all()
    ]


@router.get("/summary")
async def review_summary(session: SessionDep, _user: CurrentUserDep) -> dict[str, Any]:
    """Open counts per reason — drives the queue's filter chips and the nav badge."""
    rows = (
        await session.execute(
            select(ReviewTask.reason_code, func.count(ReviewTask.id))
            .where(ReviewTask.status.in_(_OPEN_STATES))
            .group_by(ReviewTask.reason_code)
        )
    ).all()

    by_reason = {str(reason): count for reason, count in rows}
    return {"open_total": sum(by_reason.values()), "by_reason": by_reason}


@router.get("/{task_id}", response_model=ReviewTaskOut)
async def get_review_task(
    task_id: uuid.UUID, session: SessionDep, _user: CurrentUserDep
) -> ReviewTaskOut:
    row = (
        await session.execute(
            select(ReviewTask, Invoice, Document.filename)
            .join(Invoice, Invoice.id == ReviewTask.invoice_id)
            .join(Document, Document.id == Invoice.document_id)
            .where(ReviewTask.id == task_id)
        )
    ).first()
    if row is None:
        raise NotFoundError(f"No review task {task_id}")

    task, invoice, filename = row
    return _to_out(task, invoice, filename)


@router.post("/{task_id}/claim", response_model=ReviewTaskOut)
async def claim_task(
    task_id: uuid.UUID, session: SessionDep, user: ApproverDep
) -> ReviewTaskOut:
    """Mark a task in-progress so two reviewers do not work the same invoice."""
    task = await session.get(ReviewTask, task_id)
    if task is None:
        raise NotFoundError(f"No review task {task_id}")

    if task.status is ReviewStatus.OPEN:
        task.status = ReviewStatus.IN_PROGRESS
        task.assigned_to = user.auth_user_id

    return await get_review_task(task_id, session, user)


@router.post("/{task_id}/resolve", response_model=ReviewTaskOut)
async def resolve_task(
    task_id: uuid.UUID,
    body: ResolveReviewRequest,
    session: SessionDep,
    user: ApproverDep,
) -> ReviewTaskOut:
    """Record a decision on one review task.

    * `approve` — the invoice is correct as it now stands; re-enter the pipeline.
    * `reject`  — do not post this invoice.
    * `dismiss` — this particular flag was noise; leave the invoice where it is.

    `approve` deliberately routes back through the pipeline rather than pushing
    directly. The reviewer may have fixed a vendor but not a GL code, and the
    pipeline is the thing that knows which stage still has work to do.
    """
    task = await session.get(ReviewTask, task_id)
    if task is None:
        raise NotFoundError(f"No review task {task_id}")
    if task.status in (ReviewStatus.RESOLVED, ReviewStatus.DISMISSED):
        raise ValidationError("This review task has already been resolved.")

    invoice = await session.get(Invoice, task.invoice_id)
    if invoice is None:
        raise NotFoundError("The invoice behind this task no longer exists")

    action = body.action.lower().strip()
    if action not in ("approve", "reject", "dismiss"):
        raise ValidationError("action must be one of: approve, reject, dismiss")

    task.resolved_by = user.auth_user_id
    task.resolved_at = datetime.now(UTC)
    task.resolution = {"action": action, "note": body.note}
    task.status = ReviewStatus.DISMISSED if action == "dismiss" else ReviewStatus.RESOLVED

    if action == "reject":
        invoice.status = InvoiceStatus.REJECTED
    elif action == "approve":
        remaining = await _open_task_count(session, invoice.id, excluding=task_id)
        if remaining == 0:
            # Every flag on this invoice is cleared, so it can move again. The
            # pipeline decides where it resumes, and sets invoice.status to match.
            await stages.resume_invoice(session, invoice)
        else:
            log.info(
                "review.partially_resolved",
                invoice_id=str(invoice.id), remaining_tasks=remaining,
            )

    await audit.record(
        session,
        actor=user.auth_user_id,
        action=f"review.{action}",
        entity_type="review_task",
        entity_id=task_id,
        after={
            "invoice_id": str(invoice.id),
            "reason_code": str(task.reason_code),
            "note": body.note,
        },
    )

    log.info(
        "api.review_resolved",
        task_id=str(task_id), action=action, user=user.auth_user_id,
        reason=str(task.reason_code),
    )
    return await get_review_task(task_id, session, user)


async def _open_task_count(session, invoice_id: uuid.UUID, *, excluding: uuid.UUID) -> int:
    return (
        await session.execute(
            select(func.count(ReviewTask.id)).where(
                ReviewTask.invoice_id == invoice_id,
                ReviewTask.id != excluding,
                ReviewTask.status.in_(_OPEN_STATES),
            )
        )
    ).scalar_one()


def _to_out(task: ReviewTask, invoice: Invoice, filename: str | None) -> ReviewTaskOut:
    return ReviewTaskOut(
        id=task.id,
        invoice_id=task.invoice_id,
        reason_code=str(task.reason_code),
        detail=task.detail,
        status=str(task.status),
        context=task.context or {},
        assigned_to=task.assigned_to,
        resolved_by=task.resolved_by,
        resolved_at=task.resolved_at,
        created_at=task.created_at,
        vendor_raw=invoice.vendor_raw,
        invoice_number=invoice.invoice_number,
        invoice_total=invoice.total,
        invoice_currency=invoice.currency,
        filename=filename,
    )

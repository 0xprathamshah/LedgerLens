"""Liveness, readiness and system-health endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import CurrentUser, get_current_user
from app.core.config import settings
from app.db.session import get_db
from app.llm import circuit_breaker as cb

router = APIRouter(tags=["health"])

# How long work may sit unclaimed before we call it a stall rather than a
# poll interval. The worker polls every second or so; 20s is comfortably past
# any normal claim latency without flagging a worker that is merely busy.
_STALL_GRACE_SECONDS = 20.0


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness — process is up. No dependencies touched."""
    return {"status": "ok", "env": settings.app_env}


@router.get("/health/ready")
async def readiness(
    response: Response,
    session: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    """Readiness — can we actually serve? Checks the database round trip."""
    checks: dict[str, Any] = {}
    healthy = True

    try:
        await session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {type(exc).__name__}"
        healthy = False

    checks["storage_backend"] = settings.storage_backend
    checks["configured"] = {
        "openrouter": bool(settings.openrouter_api_key),
        "llamaparse": bool(settings.llama_cloud_api_key),
        "quickbooks": bool(settings.qbo_client_id),
        "neon_auth": bool(settings.neon_auth_base_url),
        "encryption_key": bool(settings.encryption_key),
    }

    if not healthy:
        response.status_code = 503
    return {"status": "ok" if healthy else "degraded", "checks": checks}


@router.get("/health/circuits")
async def circuits(
    session: Annotated[AsyncSession, Depends(get_db)],
    _user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, Any]:
    """Breaker state per model — powers the system-health banner in the UI.

    Authenticated: `last_error` carries upstream provider messages, and the model
    line-up is not something to hand to an unauthenticated caller.
    """
    states = await cb.get_states(session)
    return {
        "models": [
            {
                "model": s.model,
                "state": str(s.state),
                "consecutive_failures": s.consecutive_failures,
                "cooldown_until": s.cooldown_until.isoformat() if s.cooldown_until else None,
                "last_error": s.last_error,
            }
            for s in states
        ],
        "primary": settings.openrouter_primary_model,
        "fallback": settings.openrouter_fallback_model,
    }


@router.get("/health/queue")
async def queue_health(
    session: Annotated[AsyncSession, Depends(get_db)],
    _user: Annotated[CurrentUser, Depends(get_current_user)],
) -> dict[str, Any]:
    """Is anything actually *working* the queue?

    This exists because of a failure mode that looks identical to slowness: an
    upload succeeds, jobs are enqueued, and then nothing happens — because no
    worker process is running. The batch sits at `processing` forever, the
    progress stream dutifully reports no change, and the UI has nothing to say.

    A worker leaves no heartbeat of its own, so idleness is not directly
    observable. What *is* observable, and is the only case that matters, is work
    that has been waiting with nobody claiming it: `waiting > 0`, nothing
    `running`, and the oldest item older than the grace period. A healthy worker
    claims within a poll interval, so anything past that is a stall.

    `run_at` is respected — a job deliberately scheduled into the future (a retry
    backoff) is not waiting, it is sleeping, and counting it would report a stall
    that resolves itself.
    """
    row = (
        await session.execute(
            text(
                """
                SELECT
                  count(*) FILTER (
                    WHERE status = 'queued' AND run_at <= now()
                  )                                                  AS waiting,
                  count(*) FILTER (
                    WHERE status = 'queued' AND run_at > now()
                  )                                                  AS scheduled,
                  count(*) FILTER (WHERE status = 'running')         AS running,
                  count(*) FILTER (WHERE status = 'dead_letter')     AS dead_lettered,
                  EXTRACT(EPOCH FROM (
                    now() - min(run_at) FILTER (
                      WHERE status = 'queued' AND run_at <= now()
                    )
                  ))                                                 AS oldest_wait_seconds,
                  EXTRACT(EPOCH FROM (
                    now() - max(greatest(locked_at, completed_at))
                  ))                                                 AS last_activity_seconds
                FROM job
                """
            )
        )
    ).one()

    waiting = int(row.waiting or 0)
    running = int(row.running or 0)
    oldest = float(row.oldest_wait_seconds) if row.oldest_wait_seconds is not None else None

    stalled = waiting > 0 and running == 0 and (oldest or 0) >= _STALL_GRACE_SECONDS

    return {
        "waiting": waiting,
        "scheduled": int(row.scheduled or 0),
        "running": running,
        "dead_lettered": int(row.dead_lettered or 0),
        "oldest_wait_seconds": oldest,
        "last_activity_seconds": (
            float(row.last_activity_seconds)
            if row.last_activity_seconds is not None
            else None
        ),
        "stalled": stalled,
        # The UI shows this verbatim, so the person staring at a stuck batch is
        # told what to *do* rather than only that something is wrong.
        "hint": "python tools/run_worker.py" if stalled else None,
    }

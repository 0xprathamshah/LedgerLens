"""Durable Postgres job queue (PROJECT.md §11).

`SELECT ... FOR UPDATE SKIP LOCKED` gives us a competing-consumers queue with no
broker to operate, and — the part that actually matters — enqueueing a job is
transactional with the data change that caused it. A pipeline stage can commit its
result and schedule the next stage atomically; there is no window where one
happened and the other did not.

Delivery is **at-least-once**. Every handler must therefore be idempotent: a
worker can die after doing the work but before marking the job done, and the job
will run again.
"""

from __future__ import annotations

import os
import socket
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.enums import JobStatus, JobType
from app.db.models import Job

log = get_logger(__name__)

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


def _claim_sql(type_filter: str) -> str:
    """Build the claim statement. Both call sites below pass a literal, so the SQL
    is fully static at import time — nothing user-supplied is ever interpolated."""
    return f"""
        WITH claimed AS (
            SELECT id
              FROM job
             WHERE run_at <= now()
               AND (
                     status = 'queued'
                  OR (status = 'running' AND lock_expires_at IS NOT NULL
                      AND lock_expires_at < now())
                   )
               {type_filter}
          ORDER BY priority ASC, run_at ASC
             LIMIT :limit
        FOR UPDATE SKIP LOCKED
        )
        UPDATE job j
           SET status = 'running',
               attempts = j.attempts + 1,
               locked_by = :worker,
               locked_at = now(),
               lock_expires_at = :expires,
               updated_at = now()
          FROM claimed c
         WHERE j.id = c.id
     RETURNING j.id
    """


_CLAIM_SQL_ANY = _claim_sql("")
_CLAIM_SQL_BY_TYPE = _claim_sql("AND job_type = ANY(:job_types)")


async def enqueue(
    session: AsyncSession,
    job_type: JobType,
    payload: dict[str, Any],
    *,
    dedupe_key: str | None = None,
    priority: int = 100,
    delay_seconds: float = 0.0,
    max_attempts: int | None = None,
) -> Job | None:
    """Schedule a job. Returns the new `Job`, or **None** if `dedupe_key` matched
    a job that is already queued or running.

    The dedupe key is the idempotency guard: enqueueing "extract invoice X" twice
    while the first is still queued or running must not produce two extractions.

    The return value is the only way a caller can tell "queued" from "one was
    already running", which is the difference between a UI that says *sync
    started* and one that says *a sync is already in progress*.
    """
    run_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)

    if dedupe_key:
        result = await session.execute(
            pg_insert(Job)
            .values(
                job_type=job_type,
                payload=payload,
                dedupe_key=dedupe_key,
                status=JobStatus.QUEUED,
                priority=priority,
                run_at=run_at,
                max_attempts=max_attempts or settings.job_max_attempts,
            )
            .on_conflict_do_nothing(index_where=text(
                "dedupe_key IS NOT NULL AND status IN ('queued', 'running')"
            ))
            .returning(Job.id)
        )
        job_id = result.scalar_one_or_none()
        if job_id is None:
            log.debug("queue.deduped", job_type=str(job_type), dedupe_key=dedupe_key)
            return None
        await session.flush()
        return await session.get(Job, job_id)

    job = Job(
        job_type=job_type,
        payload=payload,
        status=JobStatus.QUEUED,
        priority=priority,
        run_at=run_at,
        max_attempts=max_attempts or settings.job_max_attempts,
    )
    session.add(job)
    await session.flush()
    return job


async def claim(
    session: AsyncSession,
    *,
    job_types: list[JobType] | None = None,
    limit: int = 1,
) -> list[Job]:
    """Atomically claim up to `limit` runnable jobs for this worker.

    `SKIP LOCKED` means concurrent workers never block each other and never claim
    the same row. The visibility timeout (`lock_expires_at`) makes a job claimed by
    a worker that then crashed reclaimable, so work is never stranded.
    """
    now = datetime.now(UTC)
    expires = now + timedelta(seconds=settings.job_visibility_timeout_seconds)

    params: dict[str, Any] = {
        "limit": limit,
        "worker": WORKER_ID,
        "expires": expires,
    }
    if job_types:
        params["job_types"] = [str(t) for t in job_types]
        sql = _CLAIM_SQL_BY_TYPE
    else:
        sql = _CLAIM_SQL_ANY

    rows = await session.execute(text(sql), params)
    ids = [row[0] for row in rows]
    if not ids:
        return []

    from sqlalchemy import select

    return list((await session.execute(select(Job).where(Job.id.in_(ids)))).scalars())


async def mark_succeeded(session: AsyncSession, job_id: UUID) -> None:
    await session.execute(
        text(
            """
            UPDATE job
               SET status = 'succeeded', completed_at = now(), locked_by = NULL,
                   lock_expires_at = NULL, last_error = NULL, updated_at = now()
             WHERE id = :id
            """
        ),
        {"id": job_id},
    )


async def mark_failed(
    session: AsyncSession,
    job_id: UUID,
    *,
    error: str,
    retry_after: float | None = None,
    retryable: bool = True,
) -> None:
    """Re-queue with backoff, or dead-letter once attempts are exhausted.

    A non-retryable error dead-letters immediately: retrying a malformed request
    forever is how a queue fills with garbage and stops draining real work.
    """
    from sqlalchemy import select

    job = (await session.execute(select(Job).where(Job.id == job_id))).scalar_one_or_none()
    if job is None:
        return

    job.last_error = error[:4000]
    job.locked_by = None
    job.lock_expires_at = None

    if not retryable or job.attempts >= job.max_attempts:
        job.status = JobStatus.DEAD_LETTER if not retryable else JobStatus.FAILED
        job.completed_at = datetime.now(UTC)
        log.error(
            "queue.dead_letter",
            job_id=str(job_id), job_type=str(job.job_type),
            attempts=job.attempts, error=error[:200],
        )
        return

    delay = retry_after if retry_after is not None else _backoff_seconds(job.attempts)
    job.status = JobStatus.QUEUED
    job.run_at = datetime.now(UTC) + timedelta(seconds=delay)
    log.warning(
        "queue.retry_scheduled",
        job_id=str(job_id), job_type=str(job.job_type),
        attempt=job.attempts, delay_seconds=round(delay, 1),
    )


def _backoff_seconds(attempt: int) -> float:
    """Exponential backoff, capped at 10 minutes."""
    return float(min(2 ** attempt * 5, 600))


async def heartbeat(session: AsyncSession, job_id: UUID) -> None:
    """Extend the visibility timeout for a long-running job so it is not reclaimed
    out from under a worker that is still making progress."""
    await session.execute(
        text(
            """
            UPDATE job
               SET lock_expires_at = now() + make_interval(secs => :ttl), updated_at = now()
             WHERE id = :id AND locked_by = :worker
            """
        ),
        {"id": job_id, "ttl": settings.job_visibility_timeout_seconds, "worker": WORKER_ID},
    )


async def queue_depth(session: AsyncSession) -> dict[str, int]:
    """Per-status counts — a Prometheus gauge and an ops smoke test."""
    rows = await session.execute(
        text("SELECT status, count(*) FROM job GROUP BY status")
    )
    return {row[0]: row[1] for row in rows}

"""Worker loop (PROJECT.md §11).

Claims jobs from the Postgres queue and dispatches them to the stage handlers.

Each job runs in **its own session and transaction**. That isolation is the point:
one invoice failing must not roll back another invoice's progress, and a handler
that raises leaves the queue bookkeeping to a separate session that is still
healthy enough to record the failure.

Outcome handling is where the error taxonomy earns its keep:

| Outcome              | Queue action                                         |
|----------------------|------------------------------------------------------|
| success              | mark succeeded                                       |
| `NeedsReviewError`   | mark **succeeded** — escalation is a result, not a failure |
| `RetryableError`     | re-queue with backoff, honouring `retry_after`       |
| `PermanentError`     | dead-letter immediately                              |
| `IntegrityError`     | dead-letter immediately — a constraint never relents |
| anything else        | re-queue, then dead-letter once attempts run out     |

A `NeedsReviewError` marked as failure would retry an invoice that is waiting on
a human — burning attempts and eventually dead-lettering work that is proceeding
exactly as designed.

Shutdown is graceful: SIGINT/SIGTERM stops new claims and waits for in-flight
jobs, so a deploy never abandons a half-pushed bill.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from dataclasses import dataclass, field

from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.errors import NeedsReviewError, PermanentError, RetryableError
from app.core.logging import configure_logging, get_logger
from app.db.enums import JobType
from app.db.models import Job
from app.db.session import session_scope
from app.pipeline.stages import get_handler
from app.workers import queue

log = get_logger(__name__)


@dataclass(slots=True)
class WorkerStats:
    claimed: int = 0
    succeeded: int = 0
    needs_review: int = 0
    retried: int = 0
    dead_lettered: int = 0
    by_type: dict[str, int] = field(default_factory=dict)

    def note(self, job_type: JobType) -> None:
        key = str(job_type)
        self.by_type[key] = self.by_type.get(key, 0) + 1

    def summary(self) -> str:
        return (
            f"claimed={self.claimed} ok={self.succeeded} review={self.needs_review} "
            f"retried={self.retried} dead={self.dead_lettered}"
        )


class Worker:
    """Polls the queue and runs jobs up to a concurrency limit."""

    def __init__(
        self,
        *,
        concurrency: int | None = None,
        job_types: list[JobType] | None = None,
        poll_interval: float | None = None,
        once: bool = False,
    ) -> None:
        self.concurrency = concurrency or settings.worker_concurrency
        self.job_types = job_types
        self.poll_interval = poll_interval or settings.worker_poll_interval_seconds
        self.once = once
        self.stats = WorkerStats()
        self._stopping = asyncio.Event()
        self._in_flight: set[asyncio.Task] = set()

    # ── Lifecycle ─────────────────────────────────────────────────────────────
    def request_stop(self) -> None:
        if not self._stopping.is_set():
            log.info("worker.stopping", in_flight=len(self._in_flight))
            self._stopping.set()

    def install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError, AttributeError):
                # Windows event loops do not implement add_signal_handler; the
                # KeyboardInterrupt path in run() covers that case.
                loop.add_signal_handler(sig, self.request_stop)

    async def run(self) -> WorkerStats:
        log.info(
            "worker.started",
            worker_id=queue.WORKER_ID,
            concurrency=self.concurrency,
            job_types=[str(t) for t in self.job_types] if self.job_types else "all",
        )
        self.install_signal_handlers()

        try:
            while not self._stopping.is_set():
                capacity = self.concurrency - len(self._in_flight)
                if capacity <= 0:
                    await self._wait_for_capacity()
                    continue

                jobs = await self._claim(capacity)
                if not jobs:
                    if self.once:
                        break
                    await self._sleep(self.poll_interval)
                    continue

                for job in jobs:
                    self._spawn(job)

                if self.once and not await self._has_more():
                    break
        except KeyboardInterrupt:
            self.request_stop()
        finally:
            await self._drain()

        log.info("worker.stopped", stats=self.stats.summary())
        return self.stats

    async def _claim(self, capacity: int) -> list[Job]:
        async with session_scope() as session:
            jobs = await queue.claim(
                session, job_types=self.job_types, limit=min(capacity, self.concurrency)
            )
            # Detach: each job is re-loaded inside its own session by the handler.
            for job in jobs:
                session.expunge(job)
        self.stats.claimed += len(jobs)
        return jobs

    async def _has_more(self) -> bool:
        async with session_scope() as session:
            depth = await queue.queue_depth(session)
        return depth.get("queued", 0) > 0

    def _spawn(self, job: Job) -> None:
        task = asyncio.create_task(self._execute(job), name=f"job:{job.id}")
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _wait_for_capacity(self) -> None:
        if not self._in_flight:
            return
        await asyncio.wait(self._in_flight, return_when=asyncio.FIRST_COMPLETED)

    async def _sleep(self, seconds: float) -> None:
        """Sleep, but wake immediately if a stop was requested."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=seconds)

    async def _drain(self) -> None:
        if not self._in_flight:
            return
        log.info("worker.draining", in_flight=len(self._in_flight))
        await asyncio.gather(*self._in_flight, return_exceptions=True)

    # ── Execution ─────────────────────────────────────────────────────────────
    async def _execute(self, job: Job) -> None:
        import structlog

        structlog.contextvars.bind_contextvars(job_id=str(job.id), job_type=str(job.job_type))
        handler = None

        try:
            handler = get_handler(job.job_type)
        except PermanentError as exc:
            await self._finish(job, error=str(exc), retryable=False)
            return

        try:
            # The handler's own session: its work commits or rolls back as a unit,
            # independently of the queue bookkeeping below.
            async with session_scope() as session:
                await handler(session, job.payload or {})

        except NeedsReviewError as exc:
            # Not a failure. The pipeline deliberately handed this to a human.
            self.stats.needs_review += 1
            await self._succeed(job, note=f"needs review: {exc.reason_code}")

        except RetryableError as exc:
            self.stats.retried += 1
            await self._finish(
                job, error=exc.message, retryable=True, retry_after=exc.retry_after
            )

        except PermanentError as exc:
            self.stats.dead_lettered += 1
            await self._finish(job, error=exc.message, retryable=False)

        except IntegrityError as exc:
            # A constraint violation is a statement about the data, not about the
            # moment: the same write will be refused every time. Retrying it four
            # more times only delays the dead-letter and buries the cause under
            # five identical stack traces — which is exactly how a duplicate
            # invoice used to strand itself mid-pipeline.
            self.stats.dead_lettered += 1
            log.error("worker.integrity_error", error=str(exc.orig or exc))
            await self._finish(
                job, error=f"IntegrityError: {exc.orig or exc}", retryable=False
            )

        except Exception as exc:
            # Unknown failures are treated as retryable: the queue's attempt cap
            # dead-letters them soon enough, and a transient bug that a retry
            # survives is better than losing an invoice to an unclassified error.
            self.stats.retried += 1
            log.exception("worker.job_error", error=str(exc))
            await self._finish(
                job, error=f"{type(exc).__name__}: {exc}", retryable=True
            )

        else:
            self.stats.succeeded += 1
            self.stats.note(job.job_type)
            await self._succeed(job)

        finally:
            structlog.contextvars.unbind_contextvars("job_id", "job_type")

    async def _succeed(self, job: Job, note: str | None = None) -> None:
        async with session_scope() as session:
            await queue.mark_succeeded(session, job.id)
        log.info("worker.job_done", job_type=str(job.job_type), note=note)

    async def _finish(
        self,
        job: Job,
        *,
        error: str,
        retryable: bool,
        retry_after: float | None = None,
    ) -> None:
        async with session_scope() as session:
            await queue.mark_failed(
                session, job.id, error=error, retryable=retryable, retry_after=retry_after
            )


async def run_worker(
    *,
    concurrency: int | None = None,
    job_types: list[JobType] | None = None,
    once: bool = False,
) -> WorkerStats:
    """Entry point used by `tools/run_worker.py` and the tests."""
    configure_logging()
    worker = Worker(concurrency=concurrency, job_types=job_types, once=once)
    return await worker.run()

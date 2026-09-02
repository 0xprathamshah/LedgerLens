"""Per-realm QuickBooks rate limiting (PROJECT.md §9).

Intuit allows roughly 500 requests/minute and ~40 concurrent requests **per
realm**. Both limits are imposed on the company, not on our process, so the
budget has to be shared across every worker — four workers each holding a private
500/min bucket would happily send 2000/min and get throttled together.

Two independent controls:

* **Token bucket in Postgres** — the request-rate budget. Refill is computed
  arithmetically from `updated_at` inside one atomic `UPDATE ... RETURNING`, so
  there is no background timer, nothing to lose on restart, and no read-modify-
  write race between workers. A request that cannot get a token waits for exactly
  as long as the bucket needs to produce one.
* **In-process semaphore** — the concurrency budget. This one is deliberately
  per-process: it exists to stop a single worker opening 40 sockets at once, and
  the connection pool is a per-process resource anyway.

The bucket is intentionally sized slightly under Intuit's published ceiling. The
limit is enforced on their clock, not ours, and arriving at exactly 500/min means
discovering the boundary by being throttled.
"""

from __future__ import annotations

import asyncio

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.models import QBORateBucket

log = get_logger(__name__)

# Never spin: if the bucket is empty, sleep at least this long before retrying.
_MIN_WAIT_SECONDS = 0.05
_MAX_WAIT_SECONDS = 5.0

# Give up rather than block a worker forever behind a saturated realm.
_MAX_ATTEMPTS = 120

_semaphores: dict[str, asyncio.Semaphore] = {}


def concurrency_gate(realm_id: str) -> asyncio.Semaphore:
    """Per-realm, per-process concurrency limiter."""
    gate = _semaphores.get(realm_id)
    if gate is None:
        gate = asyncio.Semaphore(settings.qbo_max_concurrency)
        _semaphores[realm_id] = gate
    return gate


async def ensure_bucket(session: AsyncSession, realm_id: str) -> None:
    """Create the bucket row if this realm has never made a request."""
    capacity = settings.qbo_rate_limit_per_minute
    await session.execute(
        pg_insert(QBORateBucket)
        .values(
            realm_id=realm_id,
            tokens=float(capacity),
            capacity=capacity,
            refill_per_second=capacity / 60.0,
        )
        .on_conflict_do_nothing(index_elements=["realm_id"])
    )


# One statement does refill, availability check and debit together. Splitting
# them would open a window where two workers both see the last token.
_TAKE_TOKEN_SQL = text(
    """
    UPDATE qbo_rate_bucket
       SET tokens = LEAST(
                        capacity::double precision,
                        tokens + EXTRACT(EPOCH FROM (now() - updated_at)) * refill_per_second
                    ) - 1,
           updated_at = now()
     WHERE realm_id = :realm_id
       AND LEAST(
               capacity::double precision,
               tokens + EXTRACT(EPOCH FROM (now() - updated_at)) * refill_per_second
           ) >= 1
 RETURNING tokens
    """
)

_PEEK_SQL = text(
    """
    SELECT LEAST(
               capacity::double precision,
               tokens + EXTRACT(EPOCH FROM (now() - updated_at)) * refill_per_second
           ) AS available,
           refill_per_second
      FROM qbo_rate_bucket
     WHERE realm_id = :realm_id
    """
)


async def acquire(session: AsyncSession, realm_id: str) -> None:
    """Block until this realm may make one more request.

    Commits between attempts: the debit has to be visible to other workers
    immediately, and holding a transaction open while sleeping would pin a
    connection for no reason.
    """
    await ensure_bucket(session, realm_id)
    await session.commit()

    for attempt in range(_MAX_ATTEMPTS):
        taken = (
            await session.execute(_TAKE_TOKEN_SQL, {"realm_id": realm_id})
        ).scalar_one_or_none()
        await session.commit()

        if taken is not None:
            return

        wait = await _wait_time(session, realm_id)
        if attempt == 0:
            log.info("qbo.rate_limited", realm_id=realm_id, wait_seconds=round(wait, 2))
        await asyncio.sleep(wait)

    raise TimeoutError(
        f"Could not obtain a QuickBooks rate-limit token for realm {realm_id} "
        f"after {_MAX_ATTEMPTS} attempts"
    )


async def _wait_time(session: AsyncSession, realm_id: str) -> float:
    """How long until the bucket holds a whole token again."""
    row = (await session.execute(_PEEK_SQL, {"realm_id": realm_id})).first()
    await session.commit()

    if row is None or not row.refill_per_second:
        return _MIN_WAIT_SECONDS

    deficit = max(1.0 - float(row.available), 0.0)
    return min(max(deficit / row.refill_per_second, _MIN_WAIT_SECONDS), _MAX_WAIT_SECONDS)


async def penalise(session: AsyncSession, realm_id: str, *, seconds: float) -> None:
    """Drain the bucket after a 429 (PROJECT.md §9).

    Intuit has told us we are over the limit, which means our local accounting
    disagrees with theirs. Emptying the bucket by the amount their `Retry-After`
    implies makes every worker back off together rather than each discovering the
    throttle independently.
    """
    await session.execute(
        text(
            """
            UPDATE qbo_rate_bucket
               SET tokens = GREATEST(
                       0,
                       LEAST(capacity::double precision, tokens)
                       - (:seconds * refill_per_second)
                   ),
                   updated_at = now()
             WHERE realm_id = :realm_id
            """
        ),
        {"realm_id": realm_id, "seconds": max(seconds, 0.0)},
    )
    await session.commit()
    log.warning("qbo.rate_penalty_applied", realm_id=realm_id, seconds=round(seconds, 1))

"""Postgres-backed circuit breaker (PROJECT.md §4.2).

State lives in the `circuit_state` table, **not** in process memory. A per-process
breaker is worse than useless at this scale: it resets on every restart, and N
workers each burn N× the failure threshold against a provider that is already down
before any of them trips. One shared row means the first worker to notice protects
all of them.

    ┌────────┐  5 consecutive failures, or ≥50%  ┌──────┐
    │ CLOSED │  failure rate over 20 calls  ───▶ │ OPEN │
    └────────┘                                   └──┬───┘
         ▲                                          │ cooldown elapsed
         │ probe succeeds                  ┌────────▼────┐
         └──────────────────────────────── │  HALF_OPEN  │ ─ probe fails ─▶ OPEN (2× cooldown)
                                           └─────────────┘

What counts as a failure is a deliberate choice: transport and provider problems
do, our own bugs do not. A 400 means we sent bad JSON — tripping the breaker on
that would take the whole pipeline down over a code defect that a retry against a
different model would not fix either.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.enums import CircuitState
from app.db.models import CircuitBreakerState

log = get_logger(__name__)

# A HALF_OPEN probe that never reports back must not wedge the breaker shut.
PROBE_TIMEOUT_SECONDS = 120

# Fast-path cache so a stampede of workers does not each hit the DB to be told
# "still open". Short enough that recovery is not meaningfully delayed.
_CACHE_TTL_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class Decision:
    allowed: bool
    state: CircuitState
    is_probe: bool = False
    retry_after: float | None = None
    reason: str = ""


class _DenyCache:
    """Remembers `open until T` per model for a couple of seconds."""

    def __init__(self) -> None:
        self._entries: dict[str, tuple[float, float]] = {}  # model -> (expires_at, retry_after)

    def get(self, model: str) -> float | None:
        entry = self._entries.get(model)
        if entry is None:
            return None
        cached_until, retry_after = entry
        if time.monotonic() >= cached_until:
            self._entries.pop(model, None)
            return None
        return retry_after

    def deny(self, model: str, retry_after: float) -> None:
        self._entries[model] = (time.monotonic() + _CACHE_TTL_SECONDS, retry_after)

    def clear(self, model: str) -> None:
        self._entries.pop(model, None)


_deny_cache = _DenyCache()


async def _ensure_row(session: AsyncSession, model: str) -> None:
    await session.execute(
        pg_insert(CircuitBreakerState)
        .values(
            model=model,
            state=CircuitState.CLOSED,
            consecutive_failures=0,
            recent_outcomes=[],
            cooldown_seconds=settings.cb_base_cooldown_seconds,
        )
        .on_conflict_do_nothing(index_elements=["model"])
    )


async def _locked_row(session: AsyncSession, model: str) -> CircuitBreakerState:
    """Fetch the row with `FOR UPDATE` so concurrent workers serialise on it."""
    await _ensure_row(session, model)
    row = (
        await session.execute(
            select(CircuitBreakerState).where(CircuitBreakerState.model == model).with_for_update()
        )
    ).scalar_one()
    return row


async def check(session: AsyncSession, model: str) -> Decision:
    """Ask whether a call to `model` may proceed right now."""
    cached_retry_after = _deny_cache.get(model)
    if cached_retry_after is not None:
        return Decision(
            allowed=False,
            state=CircuitState.OPEN,
            retry_after=cached_retry_after,
            reason="breaker open (cached)",
        )

    now = datetime.now(UTC)

    # Atomically claim the single HALF_OPEN probe. Exactly one worker wins this
    # UPDATE; everyone else falls through and is denied.
    claimed = await session.execute(
        text(
            """
            UPDATE circuit_state
               SET state = 'half_open',
                   half_open_probe_at = now(),
                   updated_at = now()
             WHERE model = :model
               AND (
                     (state = 'open' AND cooldown_until IS NOT NULL AND cooldown_until <= now())
                  OR (state = 'half_open'
                      AND half_open_probe_at IS NOT NULL
                      AND half_open_probe_at < now() - make_interval(secs => :probe_timeout))
                   )
         RETURNING model
            """
        ),
        {"model": model, "probe_timeout": PROBE_TIMEOUT_SECONDS},
    )
    if claimed.first() is not None:
        log.info("circuit.probe_claimed", model=model)
        return Decision(allowed=True, state=CircuitState.HALF_OPEN, is_probe=True, reason="probe")

    row = await _locked_row(session, model)

    if row.state is CircuitState.CLOSED:
        return Decision(allowed=True, state=CircuitState.CLOSED)

    if row.state is CircuitState.HALF_OPEN:
        # Someone else holds the probe.
        return Decision(
            allowed=False,
            state=CircuitState.HALF_OPEN,
            retry_after=float(settings.cb_base_cooldown_seconds),
            reason="probe in flight",
        )

    retry_after = (
        max((row.cooldown_until - now).total_seconds(), 1.0)
        if row.cooldown_until
        else float(row.cooldown_seconds)
    )
    _deny_cache.deny(model, retry_after)
    return Decision(
        allowed=False, state=CircuitState.OPEN, retry_after=retry_after, reason="breaker open"
    )


async def record_success(session: AsyncSession, model: str) -> None:
    row = await _locked_row(session, model)
    was = row.state

    row.state = CircuitState.CLOSED
    row.consecutive_failures = 0
    row.recent_outcomes = _push_window(row.recent_outcomes, True)
    row.opened_at = None
    row.cooldown_until = None
    row.half_open_probe_at = None
    row.cooldown_seconds = settings.cb_base_cooldown_seconds  # reset the escalation
    row.last_error = None

    _deny_cache.clear(model)
    if was is not CircuitState.CLOSED:
        log.info("circuit.closed", model=model, previous_state=str(was))


async def record_failure(session: AsyncSession, model: str, *, error: str) -> None:
    """Record a failure that *counts* — the caller decides that (see `is_trip_worthy`)."""
    row = await _locked_row(session, model)

    row.consecutive_failures += 1
    row.recent_outcomes = _push_window(row.recent_outcomes, False)
    row.last_error = error[:1000]

    # A failed probe re-opens immediately with a doubled cooldown, regardless of
    # what the counters say: the provider just told us it is still unhealthy.
    if row.state is CircuitState.HALF_OPEN:
        _open(row, escalate=True)
        log.warning("circuit.probe_failed", model=model, cooldown_seconds=row.cooldown_seconds)
        _deny_cache.deny(model, float(row.cooldown_seconds))
        return

    if row.state is CircuitState.CLOSED and _should_trip(row):
        _open(row, escalate=False)
        log.error(
            "circuit.opened",
            model=model,
            consecutive_failures=row.consecutive_failures,
            window_size=len(row.recent_outcomes),
            cooldown_seconds=row.cooldown_seconds,
        )
        _deny_cache.deny(model, float(row.cooldown_seconds))


def _push_window(window: list[bool] | None, outcome: bool) -> list[bool]:
    items = list(window or [])
    items.append(outcome)
    return items[-settings.cb_window_size :]


def _should_trip(row: CircuitBreakerState) -> bool:
    if row.consecutive_failures >= settings.cb_consecutive_failure_threshold:
        return True
    window = row.recent_outcomes or []
    if len(window) < settings.cb_window_min_calls:
        return False
    failures = sum(1 for ok in window if not ok)
    return (failures / len(window)) >= settings.cb_window_failure_rate


def _open(row: CircuitBreakerState, *, escalate: bool) -> None:
    now = datetime.now(UTC)
    if escalate:
        row.cooldown_seconds = min(
            row.cooldown_seconds * 2, settings.cb_max_cooldown_seconds
        )
    else:
        row.cooldown_seconds = max(row.cooldown_seconds, settings.cb_base_cooldown_seconds)
    row.state = CircuitState.OPEN
    row.opened_at = now
    row.cooldown_until = now + timedelta(seconds=row.cooldown_seconds)
    row.half_open_probe_at = None


def is_trip_worthy(status_code: int | None, exc: BaseException | None) -> bool:
    """Should this outcome count against the breaker?

    Yes: 5xx, 408/409/429, timeouts, connection errors, schema violations that
    survived the repair ladder — the provider is unhealthy or unusable.

    No: 400 (we sent bad JSON), 401/403 (our credentials), 404 (bad model name),
    422 (our schema). These are configuration or code defects. Tripping on them
    would disable a healthy model and the fallback would fail identically.
    """
    if status_code is not None:
        if status_code in (408, 409, 429):
            return True
        if 400 <= status_code < 500:
            return False
        return status_code >= 500

    if exc is None:
        return False

    import httpx

    return isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.RemoteProtocolError,
            httpx.NetworkError,
        ),
    )


async def get_states(session: AsyncSession) -> list[CircuitBreakerState]:
    """All breaker rows — powers the system-health banner in the UI."""
    return list((await session.execute(select(CircuitBreakerState))).scalars())

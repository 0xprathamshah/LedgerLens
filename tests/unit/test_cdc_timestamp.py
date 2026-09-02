"""Guards the CDC cursor format (SUMMARY §7.20).

QuickBooks rejected `changedSince=2026-08-26T03:19:22+0000` with a 400 — a 400
is deliberately *not* trip-worthy for the circuit breaker, so the job retried,
dead-lettered, and master-data sync silently stopped while the rest of the
integration carried on working. The offset needs a colon.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.quickbooks.sync import _cdc_timestamp

# ISO 8601 with a colon in the offset and no fractional seconds.
ACCEPTED = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$")


def test_offset_uses_a_colon() -> None:
    """The exact regression: `%z` renders `+0000`, which QuickBooks rejects."""
    formatted = _cdc_timestamp(datetime(2026, 8, 26, 3, 19, 22, tzinfo=UTC))
    assert formatted == "2026-08-26T03:19:22+00:00"
    assert "+0000" not in formatted


def test_microseconds_are_dropped() -> None:
    """The cursor is `datetime.now(UTC)`, so it always carries microseconds."""
    formatted = _cdc_timestamp(datetime(2026, 8, 26, 3, 19, 22, 654321, tzinfo=UTC))
    assert formatted == "2026-08-26T03:19:22+00:00"
    assert "." not in formatted


def test_naive_datetime_is_treated_as_utc() -> None:
    """`cdc_cursor` round-trips through Postgres and can come back naive."""
    assert _cdc_timestamp(datetime(2026, 8, 26, 3, 19, 22)) == "2026-08-26T03:19:22+00:00"


def test_non_utc_input_is_converted_not_relabelled() -> None:
    """An aware non-UTC cursor must shift, not have its offset overwritten.

    13:19:22+05:30 is 07:49:22Z. Relabelling instead of converting would move
    the cursor five and a half hours into the future and skip real changes.
    """
    ist = timezone(timedelta(hours=5, minutes=30))
    formatted = _cdc_timestamp(datetime(2026, 8, 26, 13, 19, 22, tzinfo=ist))
    assert formatted == "2026-08-26T07:49:22+00:00"


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
        datetime(2026, 6, 15, 12, 0, 0, 1, tzinfo=UTC),
    ],
)
def test_output_always_matches_the_accepted_shape(moment: datetime) -> None:
    assert ACCEPTED.match(_cdc_timestamp(moment))

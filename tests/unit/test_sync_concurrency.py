"""Two master syncs of one realm must not race (SUMMARY §7.21).

Connecting a QuickBooks company enqueues a full reconcile. A human pressing
*Sync* seconds later enqueued a second one under a different dedupe key, and with
`--concurrency 3` the worker ran both. `upsert_vendors()` is a select-then-insert:
both syncs found vendor `60` absent, both inserted it, and the loser died on
`uq_vendor_realm_qbo_id`. Two jobs dead-lettered and master data stopped updating
while the rest of the integration carried on working — the same quiet failure
shape as the CDC bug in §7.20.
"""

from __future__ import annotations

from app.api.routes.qbo import _sync_dedupe_key
from app.quickbooks.oauth import _LOCK_NAMESPACE as REFRESH_NAMESPACE
from app.quickbooks.oauth import realm_lock_key
from app.quickbooks.sync import _LOCK_NAMESPACE as SYNC_NAMESPACE
from app.quickbooks.sync import SyncReport, claim_realm

REALM = "9341457771481118"


class _FakeResult:
    def __init__(self, value: bool) -> None:
        self._value = value

    def scalar_one(self) -> bool:
        return self._value


class _FakeSession:
    """Records the SQL `claim_realm` emits and answers with a fixed verdict."""

    def __init__(self, granted: bool) -> None:
        self.granted = granted
        self.statements: list[tuple[str, dict]] = []

    async def execute(self, statement, params=None):
        self.statements.append((str(statement), params or {}))
        return _FakeResult(self.granted)


class TestLockKey:
    def test_stable_across_processes(self) -> None:
        """`hash()` is salted per process; two workers would then lock different
        keys for one realm, which is precisely the race the lock exists to stop.

        Pinned to the literal CRC32 rather than compared to itself: a same-process
        comparison passes just as happily for `hash()`, so it would not catch the
        regression."""
        assert realm_lock_key(REALM) == 2_000_488_331

    def test_fits_a_postgres_signed_int(self) -> None:
        assert 0 <= realm_lock_key(REALM) <= 0x7FFF_FFFF

    def test_realms_do_not_collide(self) -> None:
        assert realm_lock_key(REALM) != realm_lock_key("9341457771481119")


def test_sync_and_refresh_use_separate_namespaces() -> None:
    """A masters sync must not block a token refresh, or vice versa."""
    assert SYNC_NAMESPACE != REFRESH_NAMESPACE


class TestClaimRealm:
    async def test_uses_the_non_blocking_lock(self) -> None:
        """`try` not `xact`: the holder is doing this exact work already."""
        session = _FakeSession(granted=True)
        assert await claim_realm(session, REALM) is True

        sql, params = session.statements[0]
        assert "pg_try_advisory_xact_lock" in sql
        assert params == {"ns": SYNC_NAMESPACE, "key": realm_lock_key(REALM)}

    async def test_lock_is_transaction_scoped(self) -> None:
        """Session scope would need an explicit unlock, which a pooled connection
        can run on the wrong socket — see the note in `oauth.py`."""
        session = _FakeSession(granted=True)
        await claim_realm(session, REALM)
        assert "_xact_lock" in session.statements[0][0]

    async def test_reports_a_held_lock_rather_than_waiting(self) -> None:
        assert await claim_realm(_FakeSession(granted=False), REALM) is False


class TestSyncReport:
    def test_skipped_summary_says_why(self) -> None:
        report = SyncReport(mode="full", skipped=True)
        assert "skipped" in report.summary()
        assert "another sync" in report.summary()

    def test_normal_summary_still_reports_counts(self) -> None:
        report = SyncReport(mode="full", vendors_created=31, accounts_created=44)
        assert "+31" in report.summary()
        assert "+44" in report.summary()
        assert "skipped" not in report.summary()


class TestDedupeKey:
    def test_connect_and_manual_full_collapse(self) -> None:
        """The exact regression: `…:initial` and `…:full` were two live jobs."""
        assert _sync_dedupe_key(REALM, full=True) == _sync_dedupe_key(REALM, full=True)
        assert "initial" not in _sync_dedupe_key(REALM, full=True)

    def test_modes_stay_separate(self) -> None:
        """A full reconcile and a CDC pass are different work; both may be pending."""
        assert _sync_dedupe_key(REALM, full=True) != _sync_dedupe_key(REALM, full=False)

    def test_realms_stay_separate(self) -> None:
        assert _sync_dedupe_key(REALM, full=True) != _sync_dedupe_key("other", full=True)

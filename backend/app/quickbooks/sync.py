"""QuickBooks master-data sync (PROJECT.md §9).

Vendors and the Chart of Accounts are the inputs to matching (§6) and coding
(§7), so they have to mirror QuickBooks closely. Two modes:

* **Incremental (CDC)** — `/cdc?entities=Vendor,Account&changedSince=` returns
  only what moved. Cheap enough to run every 15 minutes.
* **Full reconcile** — queries everything. Runs nightly, because CDC catches
  changes but drifts: a request that fails after we advance the cursor loses
  those rows forever, and CDC's own retention window is finite.

Both paths funnel into the same read-then-write, which converges on the same
state when a sync runs twice in *sequence*. That matters because the job queue is
at-least-once (§11).

Running twice **at the same time** is a different problem, and it was a live bug.
`upsert_vendors()` selects the existing rows, finds none, and inserts — so two
concurrent syncs of one realm both decide vendor `60` is new and the loser dies
on `uq_vendor_realm_qbo_id`. Connecting a company enqueues a full sync, and a
human pressing *Sync* seconds later enqueues another under a different dedupe
key; with `--concurrency 3` the worker runs both. Both dead-lettered, and master
data silently stopped updating.

A **transaction-scoped advisory lock** keyed on the realm fixes it, mirroring the
one `oauth.py` uses for token refresh but in its own namespace so a sync and a
refresh never block each other. The lock is *tried*, not waited on: two
concurrent syncs of the same realm are the same work, so the second returns a
`skipped` report rather than queueing up to redo what is already in flight.

The CDC cursor is only advanced **after** a successful apply. Advancing it first
would mean a mid-sync failure silently skips the rows we never processed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import GLAccount, QBOConnection, Vendor
from app.quickbooks import client, mappers
from app.quickbooks.oauth import realm_lock_key

log = get_logger(__name__)

CDC_ENTITIES = ["Vendor", "Account"]

# QuickBooks CDC only retains ~30 days. If our cursor is older than this the
# incremental path cannot be trusted and we fall back to a full reconcile.
CDC_MAX_AGE = timedelta(days=25)

# Distinct from `oauth._LOCK_NAMESPACE` (…0001) on purpose: a masters sync and a
# token refresh touch the same realm but must never wait on each other.
_LOCK_NAMESPACE = 0x4C4C_0002  # "LL" + 2 — masters sync


@dataclass(slots=True)
class SyncReport:
    vendors_created: int = 0
    vendors_updated: int = 0
    accounts_created: int = 0
    accounts_updated: int = 0
    mode: str = "incremental"
    skipped: bool = False
    errors: list[str] = field(default_factory=list)

    @property
    def total_changes(self) -> int:
        return (
            self.vendors_created
            + self.vendors_updated
            + self.accounts_created
            + self.accounts_updated
        )

    def summary(self) -> str:
        if self.skipped:
            return f"{self.mode}: skipped, another sync holds this realm"
        return (
            f"{self.mode}: vendors +{self.vendors_created}/~{self.vendors_updated}, "
            f"accounts +{self.accounts_created}/~{self.accounts_updated}"
        )


# ══════════════════════════════════════════════════════════════════════════════
# Upserts
# ══════════════════════════════════════════════════════════════════════════════
async def upsert_vendors(
    session: AsyncSession, rows: list[dict[str, Any]], *, realm_id: str, report: SyncReport
) -> None:
    if not rows:
        return

    ids = [str(row["Id"]) for row in rows if row.get("Id")]
    existing = {
        vendor.qbo_vendor_id: vendor
        for vendor in (
            await session.execute(
                select(Vendor).where(
                    Vendor.realm_id == realm_id, Vendor.qbo_vendor_id.in_(ids)
                )
            )
        ).scalars()
    }

    for row in rows:
        qbo_id = str(row.get("Id") or "")
        if not qbo_id:
            continue

        vendor = existing.get(qbo_id)
        if vendor is None:
            vendor = Vendor(realm_id=realm_id, qbo_vendor_id=qbo_id)
            session.add(vendor)
            existing[qbo_id] = vendor
            report.vendors_created += 1
        else:
            report.vendors_updated += 1

        mappers.apply_vendor(row, vendor, realm_id=realm_id)


async def upsert_accounts(
    session: AsyncSession, rows: list[dict[str, Any]], *, realm_id: str, report: SyncReport
) -> None:
    if not rows:
        return

    ids = [str(row["Id"]) for row in rows if row.get("Id")]
    existing = {
        account.qbo_account_id: account
        for account in (
            await session.execute(
                select(GLAccount).where(
                    GLAccount.realm_id == realm_id, GLAccount.qbo_account_id.in_(ids)
                )
            )
        ).scalars()
    }

    for row in rows:
        qbo_id = str(row.get("Id") or "")
        if not qbo_id:
            continue

        account = existing.get(qbo_id)
        if account is None:
            account = GLAccount(realm_id=realm_id, qbo_account_id=qbo_id)
            session.add(account)
            existing[qbo_id] = account
            report.accounts_created += 1
        else:
            report.accounts_updated += 1

        mappers.apply_account(row, account, realm_id=realm_id)


async def claim_realm(session: AsyncSession, realm_id: str) -> bool:
    """Take the per-realm sync lock, or report that someone else holds it.

    `pg_try_advisory_xact_lock` rather than the blocking form: a sync that cannot
    get the lock has nothing useful to wait for. The holder is reading the same
    vendors and accounts from the same company and will write the same rows, so
    waiting would only repeat finished work against a now-stale HTTP response.

    Transaction-scoped for the reason `oauth.py` sets out at length — the release
    has to happen at commit, on the connection that took it, or a pooled
    connection can carry a lock nobody can unlock. Being transaction-scoped also
    means the lock covers everything else the caller's transaction goes on to do,
    `sync_company_profile()` included.

    Re-entrant within one transaction, which `incremental_sync()` relies on when
    it falls back to `full_sync()`: the same session asking twice succeeds twice.
    """
    granted = (
        await session.execute(
            text("SELECT pg_try_advisory_xact_lock(:ns, :key)"),
            {"ns": _LOCK_NAMESPACE, "key": realm_lock_key(realm_id)},
        )
    ).scalar_one()
    if not granted:
        log.info("qbo.sync_already_running", realm_id=realm_id)
    return bool(granted)


# ══════════════════════════════════════════════════════════════════════════════
# Sync entry points
# ══════════════════════════════════════════════════════════════════════════════
async def full_sync(session: AsyncSession, *, realm_id: str) -> SyncReport:
    """Query every vendor and account and reconcile.

    Deliberately includes inactive rows: a vendor deactivated in QuickBooks must
    become inactive here too, or the matcher keeps proposing it.
    """
    report = SyncReport(mode="full")
    if not await claim_realm(session, realm_id):
        report.skipped = True
        return report

    vendors = await client.query_all(session, realm_id=realm_id, select_from="Vendor")
    await upsert_vendors(session, vendors, realm_id=realm_id, report=report)

    accounts = await client.query_all(session, realm_id=realm_id, select_from="Account")
    await upsert_accounts(session, accounts, realm_id=realm_id, report=report)

    await _mark_cursor(session, realm_id)
    log.info("qbo.full_sync_complete", realm_id=realm_id, summary=report.summary())
    return report


async def incremental_sync(session: AsyncSession, *, realm_id: str) -> SyncReport:
    """CDC sync since the stored cursor, falling back to full when unusable."""
    if not await claim_realm(session, realm_id):
        return SyncReport(mode="incremental", skipped=True)

    connection = (
        await session.execute(select(QBOConnection).where(QBOConnection.realm_id == realm_id))
    ).scalar_one_or_none()

    cursor = connection.cdc_cursor if connection else None
    if cursor is None:
        log.info("qbo.cdc_no_cursor", realm_id=realm_id)
        return await full_sync(session, realm_id=realm_id)

    if cursor.tzinfo is None:
        cursor = cursor.replace(tzinfo=UTC)

    if datetime.now(UTC) - cursor > CDC_MAX_AGE:
        # Past QuickBooks' CDC retention: the response would be silently
        # incomplete, which is worse than an expensive full sync.
        log.warning("qbo.cdc_cursor_stale", realm_id=realm_id, cursor=cursor.isoformat())
        return await full_sync(session, realm_id=realm_id)

    report = SyncReport(mode="incremental")
    changes = await client.cdc(
        session,
        realm_id=realm_id,
        entities=CDC_ENTITIES,
        changed_since=_cdc_timestamp(cursor),
    )

    await upsert_vendors(session, changes.get("Vendor", []), realm_id=realm_id, report=report)
    await upsert_accounts(session, changes.get("Account", []), realm_id=realm_id, report=report)

    # Only now, after a successful apply. Advancing first would skip whatever a
    # mid-sync failure left unprocessed, permanently.
    await _mark_cursor(session, realm_id)

    log.info("qbo.incremental_sync_complete", realm_id=realm_id, summary=report.summary())
    return report


def _cdc_timestamp(moment: datetime) -> str:
    """Format a cursor the way QuickBooks' CDC endpoint actually accepts.

    `strftime("%z")` renders the UTC offset as `+0000`, and QuickBooks rejects
    that with a 400: *"value 2026-08-26T03:19:22+0000 is not valid for property
    'MetaData.LastUpdatedTime'"*. ISO 8601 wants a colon in the offset, which is
    exactly what `datetime.isoformat()` produces — `+00:00`.

    Microseconds are dropped because the API takes second precision, and a
    cursor is only ever compared against QuickBooks' own timestamps.

    The failure mode this caused is worth remembering: the request is rejected
    with a 400, which `is_trip_worthy()` correctly declines to count against the
    circuit breaker, so the job simply retried and dead-lettered. Master data
    then stops syncing while every other part of the integration keeps working.
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).replace(microsecond=0).isoformat()


async def _mark_cursor(session: AsyncSession, realm_id: str) -> None:
    connection = (
        await session.execute(select(QBOConnection).where(QBOConnection.realm_id == realm_id))
    ).scalar_one_or_none()
    if connection is None:
        return
    now = datetime.now(UTC)
    connection.cdc_cursor = now
    connection.last_masters_sync_at = now


async def sync_company_profile(session: AsyncSession, *, realm_id: str) -> dict[str, Any]:
    """Refresh company name, home currency and the multi-currency flag.

    V006 needs the home currency, and whether multi-currency is enabled decides
    if a foreign-currency invoice is a hard error or perfectly normal.
    """
    info = await client.company_info(session, realm_id=realm_id)

    connection = (
        await session.execute(select(QBOConnection).where(QBOConnection.realm_id == realm_id))
    ).scalar_one_or_none()

    if connection is not None:
        connection.company_name = (info.get("CompanyName") or info.get("LegalName") or "")[:512] or None
        currency = (info.get("Country") and (info.get("CurrencyRef") or {}).get("value")) or None
        if not currency:
            currency = (info.get("CurrencyRef") or {}).get("value")
        if currency:
            connection.home_currency = str(currency).upper()[:3]
        connection.multicurrency_enabled = _multicurrency_enabled(info)

    log.info(
        "qbo.company_profile_synced",
        realm_id=realm_id,
        company=connection.company_name if connection else None,
    )
    return info


def _multicurrency_enabled(info: dict[str, Any]) -> bool:
    """Read the MultiCurrencyEnabled preference out of CompanyInfo.

    It arrives as a name/value pair inside `NameValue`, not as a first-class
    field, and the value is the string "true"/"false".
    """
    for pair in info.get("NameValue", []) or []:
        if str(pair.get("Name", "")).lower() == "multicurrencyenabled":
            return str(pair.get("Value", "")).lower() == "true"
    return False

"""Push a validated invoice to QuickBooks as an unpaid Bill (PROJECT.md §9).

**A retry must never create a second bill.** That is the whole design problem
here — everything else is bookkeeping. Three independent layers guard it, because
each one has a hole the others cover:

1. **`RequestId` on the POST.** Intuit dedupes server-side for ~24h. Covers the
   common case: we sent the request, the response was lost, we retry with the
   same id and Intuit returns the original Bill instead of creating another.
   Hole: only works if the id is stable across retries, so it is persisted in
   `qbo_push` *before* the call, not generated per attempt.

2. **Pre-flight query** for a Bill with the same `DocNumber` + `VendorRef`.
   Covers a retry after the RequestId window has expired, and covers a bill
   somebody created by hand.
   Hole: costs an API call, and races with a concurrent push.

3. **Local `qbo_push` row written before the call, reconciled after.** Covers the
   worst case: the process dies between sending and recording. On restart we
   find a `pending` row and *query* rather than blindly re-posting.
   This is why a timeout never triggers a naive retry — an ambiguous outcome is
   resolved by asking QuickBooks what happened, never by asserting it again.

The Bill lands **unpaid**. QuickBooks has no native approval state, so an unpaid
AP entry *is* the ready-to-approve draft; approval itself lives in LedgerLens.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    NotFoundError,
    QuickBooksBusinessFault,
    QuickBooksError,
    RetryableError,
)
from app.core.logging import get_logger
from app.db.enums import InvoiceStatus, PushStatus
from app.db.models import (
    GLAccount,
    Invoice,
    InvoiceLineItem,
    QBOPush,
    Vendor,
)
from app.quickbooks import client, mappers

log = get_logger(__name__)


@dataclass(slots=True)
class PushResult:
    status: PushStatus
    qbo_bill_id: str | None = None
    doc_number: str | None = None
    already_existed: bool = False
    fault_code: str | None = None
    fault_message: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status in (PushStatus.SUCCEEDED, PushStatus.RECONCILED)


async def push_invoice(
    session: AsyncSession, invoice: Invoice, *, realm_id: str
) -> PushResult:
    """Create (or recover) the QuickBooks Bill for `invoice`. Idempotent."""
    # ── Already pushed? Nothing to do. ──
    settled = (
        await session.execute(
            select(QBOPush).where(
                QBOPush.invoice_id == invoice.id,
                QBOPush.status.in_([PushStatus.SUCCEEDED, PushStatus.RECONCILED]),
            )
        )
    ).scalars().first()
    if settled is not None:
        log.info(
            "qbo.push_already_done",
            invoice_id=str(invoice.id), bill_id=settled.qbo_bill_id,
        )
        return PushResult(
            status=settled.status,
            qbo_bill_id=settled.qbo_bill_id,
            doc_number=settled.doc_number,
            already_existed=True,
        )

    vendor, default_account, line_items, accounts_by_id = await _load_inputs(session, invoice)
    payload = mappers.build_bill(
        invoice,
        line_items,
        vendor=vendor,
        default_account=default_account,
        accounts_by_id=accounts_by_id,
    )

    # ── Layer 3: claim or reuse a pending attempt row, with a stable RequestId. ──
    attempt = await _claim_attempt(session, invoice, realm_id=realm_id, payload=payload)

    # A pending row from a previous run means we may already have posted. Ask
    # QuickBooks before asserting anything (PROJECT.md §9).
    if attempt.attempt > 1:
        recovered = await reconcile(session, invoice, realm_id=realm_id, attempt=attempt)
        if recovered is not None:
            return recovered

    # ── Layer 2: pre-flight duplicate check. ──
    if payload.doc_number:
        existing = await _find_existing_bill(
            session, realm_id=realm_id, doc_number=payload.doc_number,
            vendor_qbo_id=vendor.qbo_vendor_id,
        )
        if existing is not None:
            log.info(
                "qbo.bill_already_exists",
                invoice_id=str(invoice.id), bill_id=existing.get("Id"),
            )
            return _settle(attempt, invoice, existing, status=PushStatus.RECONCILED)

    # ── Layer 1: RequestId, so Intuit dedupes server-side. ──
    try:
        response = await client.request(
            session,
            realm_id=realm_id,
            method="POST",
            path="bill",
            params={"requestid": attempt.request_id},
            json_body=payload.body,
        )
    except QuickBooksBusinessFault as fault:
        return await _handle_business_fault(
            session, invoice, attempt, fault, realm_id=realm_id, payload=payload,
            vendor_qbo_id=vendor.qbo_vendor_id,
        )
    except RetryableError:
        # Ambiguous: the request may or may not have landed. Leave the attempt
        # `pending` so the next run reconciles instead of re-posting.
        attempt.status = PushStatus.PENDING
        log.warning("qbo.push_ambiguous", invoice_id=str(invoice.id))
        raise

    bill = response.get("Bill") or {}
    if not bill.get("Id"):
        raise QuickBooksError(
            "QuickBooks accepted the Bill but returned no Id.",
            details={"response": str(response)[:400]},
        )

    return _settle(attempt, invoice, bill, status=PushStatus.SUCCEEDED)


# ══════════════════════════════════════════════════════════════════════════════
# Inputs
# ══════════════════════════════════════════════════════════════════════════════
async def _load_inputs(
    session: AsyncSession, invoice: Invoice
) -> tuple[Vendor, GLAccount, list[InvoiceLineItem], dict[Any, GLAccount]]:
    if invoice.vendor_id is None:
        raise QuickBooksError("Cannot push an invoice with no matched vendor.")
    if invoice.gl_account_id is None:
        raise QuickBooksError("Cannot push an invoice with no GL account.")

    vendor = await session.get(Vendor, invoice.vendor_id)
    if vendor is None:
        raise NotFoundError("The matched vendor no longer exists.")

    default_account = await session.get(GLAccount, invoice.gl_account_id)
    if default_account is None:
        raise NotFoundError("The assigned GL account no longer exists.")

    line_items = list(
        (
            await session.execute(
                select(InvoiceLineItem)
                .where(InvoiceLineItem.invoice_id == invoice.id)
                .order_by(InvoiceLineItem.line_no)
            )
        ).scalars()
    )

    per_line_ids = {i.gl_account_id for i in line_items if i.gl_account_id}
    accounts_by_id: dict[Any, GLAccount] = {}
    if per_line_ids:
        accounts_by_id = {
            account.id: account
            for account in (
                await session.execute(select(GLAccount).where(GLAccount.id.in_(per_line_ids)))
            ).scalars()
        }

    return vendor, default_account, line_items, accounts_by_id


async def _claim_attempt(
    session: AsyncSession,
    invoice: Invoice,
    *,
    realm_id: str,
    payload: mappers.BillPayload,
) -> QBOPush:
    """Reuse the pending attempt row if there is one, else create it.

    Reusing it is what keeps `request_id` stable across retries — a fresh id per
    attempt would defeat Intuit's server-side dedupe entirely.
    """
    pending = (
        await session.execute(
            select(QBOPush)
            .where(QBOPush.invoice_id == invoice.id, QBOPush.status == PushStatus.PENDING)
            .order_by(QBOPush.created_at.desc())
        )
    ).scalars().first()

    if pending is not None:
        pending.attempt += 1
        pending.request_payload = payload.body
        pending.doc_number = payload.doc_number
        await session.flush()
        return pending

    attempt = QBOPush(
        invoice_id=invoice.id,
        realm_id=realm_id,
        # Deterministic per invoice, so even a lost row regenerates the same id.
        request_id=uuid.uuid5(uuid.NAMESPACE_URL, f"ledgerlens:bill:{invoice.id}").hex,
        doc_number=payload.doc_number,
        status=PushStatus.PENDING,
        attempt=1,
        request_payload=payload.body,
    )
    session.add(attempt)
    await session.flush()
    return attempt


# ══════════════════════════════════════════════════════════════════════════════
# Duplicate detection and reconciliation
# ══════════════════════════════════════════════════════════════════════════════
def _safe_doc_number(doc_number: str) -> str | None:
    """Sanitise a DocNumber for interpolation into an Intuit query.

    This value originates in an extracted PDF, so it is attacker-influenced: a
    crafted invoice could put quotes or clause keywords in the invoice number.
    Escaping quotes alone is not enough to rely on, so we take the stricter route
    and require the value to match the character set a real DocNumber uses.
    Anything else returns None and the caller skips the pre-flight check — losing
    one of three idempotency layers is an acceptable trade for never
    interpolating hostile text, and layers 1 and 3 still hold.
    """
    candidate = doc_number.strip()
    if not candidate or len(candidate) > mappers.DOC_NUMBER_MAX:
        return None
    if not all(c.isalnum() or c in "-_/. " for c in candidate):
        log.warning("qbo.doc_number_unsafe_for_query", doc_number=candidate[:40])
        return None
    return candidate


async def _find_existing_bill(
    session: AsyncSession, *, realm_id: str, doc_number: str, vendor_qbo_id: str
) -> dict[str, Any] | None:
    """Look for a Bill already carrying this DocNumber for this vendor."""
    safe = _safe_doc_number(doc_number)
    if safe is None:
        return None

    rows = await client.query(
        session,
        realm_id=realm_id,
        # S608: Intuit's query language over HTTPS, not SQL against our database,
        # and `safe` is restricted to an alphanumeric-plus-separators charset.
        statement=(
            f"SELECT * FROM Bill WHERE DocNumber = '{safe}' MAXRESULTS 5"  # noqa: S608
        ),
    )
    for row in rows:
        if str((row.get("VendorRef") or {}).get("value")) == str(vendor_qbo_id):
            return row
    return None


async def reconcile(
    session: AsyncSession,
    invoice: Invoice,
    *,
    realm_id: str,
    attempt: QBOPush | None = None,
) -> PushResult | None:
    """Ask QuickBooks whether a previous ambiguous attempt actually landed.

    Called instead of a blind retry whenever an attempt row is left `pending` —
    a timeout, a crash, a dropped connection. Returns None when nothing was
    found, meaning it is safe to post.
    """
    if attempt is None:
        attempt = (
            await session.execute(
                select(QBOPush)
                .where(QBOPush.invoice_id == invoice.id, QBOPush.status == PushStatus.PENDING)
                .order_by(QBOPush.created_at.desc())
            )
        ).scalars().first()
    if attempt is None or not attempt.doc_number:
        return None

    vendor = await session.get(Vendor, invoice.vendor_id) if invoice.vendor_id else None
    if vendor is None:
        return None

    log.info(
        "qbo.reconciling", invoice_id=str(invoice.id), doc_number=attempt.doc_number
    )
    existing = await _find_existing_bill(
        session,
        realm_id=realm_id,
        doc_number=attempt.doc_number,
        vendor_qbo_id=vendor.qbo_vendor_id,
    )
    if existing is None:
        log.info("qbo.reconcile_clean", invoice_id=str(invoice.id))
        return None

    log.info(
        "qbo.reconcile_found_bill",
        invoice_id=str(invoice.id), bill_id=existing.get("Id"),
    )
    return _settle(attempt, invoice, existing, status=PushStatus.RECONCILED)


async def _handle_business_fault(
    session: AsyncSession,
    invoice: Invoice,
    attempt: QBOPush,
    fault: QuickBooksBusinessFault,
    *,
    realm_id: str,
    payload: mappers.BillPayload,
    vendor_qbo_id: str,
) -> PushResult:
    """A 6xxx fault. Never retried — but 6140 may mean *we* already posted it."""
    details = fault.details or {}
    attempt.fault_code = str(details.get("intuit_code") or "")[:32] or None
    attempt.fault_message = fault.message[:4000]

    if details.get("is_duplicate") and payload.doc_number:
        existing = await _find_existing_bill(
            session, realm_id=realm_id,
            doc_number=payload.doc_number, vendor_qbo_id=vendor_qbo_id,
        )
        if existing is not None:
            # Our own earlier attempt landed after all. Adopt it rather than
            # reporting a failure a human would have to investigate by hand.
            log.info(
                "qbo.duplicate_resolved_to_existing",
                invoice_id=str(invoice.id), bill_id=existing.get("Id"),
            )
            return _settle(attempt, invoice, existing, status=PushStatus.RECONCILED)

    attempt.status = PushStatus.FAILED
    log.warning(
        "qbo.push_rejected",
        invoice_id=str(invoice.id), code=attempt.fault_code,
        message=fault.message[:200],
    )
    return PushResult(
        status=PushStatus.FAILED,
        doc_number=payload.doc_number,
        fault_code=attempt.fault_code,
        fault_message=fault.message,
    )


def _settle(
    attempt: QBOPush, invoice: Invoice, bill: dict[str, Any], *, status: PushStatus
) -> PushResult:
    """Record a successful outcome.

    The bill id is written to our row **before** the invoice is marked pushed
    (§9 layer 3), so a crash between the two leaves a recoverable record rather
    than an invoice that looks unpushed but has a Bill behind it.
    """
    bill_id = str(bill.get("Id"))
    attempt.qbo_bill_id = bill_id
    attempt.status = status
    attempt.response_payload = bill
    attempt.pushed_at = datetime.now(UTC)
    if bill.get("DocNumber"):
        attempt.doc_number = str(bill["DocNumber"])

    invoice.status = InvoiceStatus.PUSHED

    log.info(
        "qbo.push_settled",
        invoice_id=str(invoice.id), bill_id=bill_id, status=str(status),
    )
    return PushResult(
        status=status,
        qbo_bill_id=bill_id,
        doc_number=attempt.doc_number,
        already_existed=status is PushStatus.RECONCILED,
    )

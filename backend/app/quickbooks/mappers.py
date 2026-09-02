"""Translation between QuickBooks payloads and our models (PROJECT.md §9).

Two directions:

* **Inbound** — Vendor and Account rows from the sync jobs into `vendor` /
  `gl_account`.
* **Outbound** — a validated `invoice` into a QuickBooks Bill.

The outbound direction has one constraint that shapes everything: **QuickBooks
computes `TotalAmt` as the sum of the Bill's lines.** It does not accept a total
we assert. So the lines we send must add up to the total we validated, or the
Bill posts for a different amount than the invoice we approved — a silent
discrepancy that only surfaces at reconciliation.

That is why tax, shipping and discount become their own lines rather than being
dropped. The arithmetic mirrors rule V002 exactly:

    Σ line items + tax + shipping − discount = total

V002 has already proven that identity holds for this invoice before we get here,
so the Bill total is guaranteed to equal the invoice total. `assert_balanced()`
re-checks it against the built payload anyway — a mapping bug is the one way a
validated invoice could still post for the wrong amount.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.core.errors import QuickBooksError
from app.core.logging import get_logger
from app.db.models import GLAccount, Invoice, InvoiceLineItem, Vendor
from app.matching.vendor_matcher import normalise

log = get_logger(__name__)

# QuickBooks truncates DocNumber beyond 21 characters.
DOC_NUMBER_MAX = 21
CENTS = Decimal("0.01")

# Accounts QuickBooks will not accept on an expense line.
_NON_POSTABLE_TYPES = {"Accounts Receivable", "Accounts Payable"}


def to_money(value: Decimal | None) -> float:
    """Decimal -> the JSON number QuickBooks expects.

    Converted to float only here, at the wire boundary, and only after rounding
    to cents. Everything upstream stays Decimal so no arithmetic ever happens in
    binary floating point.
    """
    if value is None:
        return 0.0
    return float(value.quantize(CENTS, rounding=ROUND_HALF_UP))


# ══════════════════════════════════════════════════════════════════════════════
# Inbound — QuickBooks -> our models
# ══════════════════════════════════════════════════════════════════════════════
def apply_vendor(row: dict[str, Any], vendor: Vendor, *, realm_id: str) -> Vendor:
    """Populate a `vendor` row from a QuickBooks Vendor payload."""
    display_name = (
        row.get("DisplayName")
        or row.get("CompanyName")
        or _person_name(row)
        or f"Vendor {row.get('Id')}"
    )

    vendor.realm_id = realm_id
    vendor.qbo_vendor_id = str(row["Id"])
    vendor.display_name = display_name[:512]
    vendor.normalized_name = normalise(display_name)[:512]
    vendor.active = bool(row.get("Active", True))
    vendor.qbo_sync_token = str(row.get("SyncToken")) if row.get("SyncToken") is not None else None

    currency = (row.get("CurrencyRef") or {}).get("value")
    vendor.currency = str(currency).upper()[:3] if currency else None

    updated = (row.get("MetaData") or {}).get("LastUpdatedTime")
    if updated:
        vendor.qbo_updated_at = _parse_qbo_time(updated)

    return vendor


def _person_name(row: dict[str, Any]) -> str | None:
    parts = [row.get("GivenName"), row.get("FamilyName")]
    joined = " ".join(p for p in parts if p)
    return joined or None


def apply_account(row: dict[str, Any], account: GLAccount, *, realm_id: str) -> GLAccount:
    """Populate a `gl_account` row from a QuickBooks Account payload."""
    account.realm_id = realm_id
    account.qbo_account_id = str(row["Id"])
    account.name = str(row.get("Name", ""))[:512]
    account.fully_qualified_name = str(row.get("FullyQualifiedName") or row.get("Name", ""))[:1024]
    account.acct_num = str(row["AcctNum"])[:64] if row.get("AcctNum") else None
    account.account_type = str(row.get("AccountType") or "")[:128] or None
    account.account_sub_type = str(row.get("AccountSubType") or "")[:128] or None
    account.classification = str(row.get("Classification") or "")[:64] or None
    account.active = bool(row.get("Active", True))
    account.qbo_sync_token = str(row.get("SyncToken")) if row.get("SyncToken") is not None else None

    # A sub-account whose parent is a header account still posts fine; what
    # cannot take a bill line is the AR/AP control accounts.
    account.is_postable = account.account_type not in _NON_POSTABLE_TYPES

    return account


def _parse_qbo_time(value: str):
    from datetime import datetime

    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ══════════════════════════════════════════════════════════════════════════════
# Outbound — our invoice -> QuickBooks Bill
# ══════════════════════════════════════════════════════════════════════════════
@dataclass(frozen=True, slots=True)
class BillPayload:
    body: dict[str, Any]
    doc_number: str | None
    total: Decimal

    @property
    def line_count(self) -> int:
        return len(self.body.get("Line", []))


def build_bill(
    invoice: Invoice,
    line_items: list[InvoiceLineItem],
    *,
    vendor: Vendor,
    default_account: GLAccount,
    accounts_by_id: dict[Any, GLAccount] | None = None,
    trace_note: bool = True,
) -> BillPayload:
    """Map a validated invoice onto a QuickBooks Bill payload.

    The Bill lands **unpaid**, which is the "ready-to-approve draft" from the
    brief — QuickBooks has no native approval state, so approval lives in
    LedgerLens and the unpaid AP entry is the artefact (PROJECT.md §9).
    """
    accounts_by_id = accounts_by_id or {}

    if invoice.total is None:
        raise QuickBooksError("Cannot build a Bill for an invoice with no total.")

    lines: list[dict[str, Any]] = []

    for item in line_items:
        if item.amount is None:
            continue
        account = accounts_by_id.get(item.gl_account_id) or default_account
        lines.append(
            _expense_line(
                amount=item.amount,
                description=item.description,
                account=account,
            )
        )

    line_sum = sum(
        (i.amount for i in line_items if i.amount is not None), start=Decimal("0")
    )

    if not lines:
        # No usable line detail — post the whole invoice as one line so the Bill
        # still balances to the validated total.
        lines.append(
            _expense_line(
                amount=invoice.total,
                description=invoice.memo or f"Invoice {invoice.invoice_number or ''}".strip(),
                account=default_account,
            )
        )
    else:
        # Tax, shipping and discount become their own lines. Without them the
        # Bill would post for the subtotal, not the total.
        for label, amount, sign in (
            ("Sales tax", invoice.tax, 1),
            ("Shipping", invoice.shipping, 1),
            ("Discount", invoice.discount, -1),
        ):
            if amount:
                lines.append(
                    _expense_line(
                        amount=amount * sign,
                        description=label,
                        account=default_account,
                    )
                )

        # If the extracted subtotal disagreed with the line sum but V002 still
        # passed (within tolerance), a residual cent can remain. Absorb it rather
        # than post a Bill whose total differs from the approved invoice.
        residual = invoice.total - (
            line_sum
            + (invoice.tax or Decimal("0"))
            + (invoice.shipping or Decimal("0"))
            - (invoice.discount or Decimal("0"))
        )
        if residual.quantize(CENTS) != Decimal("0.00"):
            log.info(
                "qbo.rounding_line_added",
                invoice_id=str(invoice.id),
                residual=str(residual),
            )
            lines.append(
                _expense_line(
                    amount=residual,
                    description="Rounding adjustment",
                    account=default_account,
                )
            )

    doc_number = _doc_number(invoice)

    body: dict[str, Any] = {
        "VendorRef": {"value": vendor.qbo_vendor_id, "name": vendor.display_name},
        "Line": lines,
    }
    if doc_number:
        body["DocNumber"] = doc_number
    if invoice.invoice_date:
        body["TxnDate"] = invoice.invoice_date.isoformat()
    if invoice.due_date:
        body["DueDate"] = invoice.due_date.isoformat()
    if invoice.currency:
        body["CurrencyRef"] = {"value": invoice.currency.upper()}
    if trace_note:
        # The audit breadcrumb from the brief: given a Bill in QuickBooks, this
        # is how someone finds the LedgerLens record and the source PDF.
        body["PrivateNote"] = f"LedgerLens trace {invoice.id}"

    payload = BillPayload(body=body, doc_number=doc_number, total=invoice.total)
    assert_balanced(payload, invoice.total)
    return payload


def _expense_line(
    *, amount: Decimal, description: str | None, account: GLAccount
) -> dict[str, Any]:
    line: dict[str, Any] = {
        "DetailType": "AccountBasedExpenseLineDetail",
        "Amount": to_money(amount),
        "AccountBasedExpenseLineDetail": {
            "AccountRef": {"value": account.qbo_account_id, "name": account.name}
        },
    }
    if description:
        line["Description"] = description[:4000]
    return line


def _doc_number(invoice: Invoice) -> str | None:
    """QuickBooks truncates DocNumber past 21 characters.

    We truncate deliberately and keep the *tail*, because invoice numbers are
    usually prefixed with a constant vendor code and differentiated by the
    trailing sequence — chopping the end would collide every invoice from one
    vendor onto the same DocNumber and trip Intuit's 6140 duplicate check.
    """
    if not invoice.invoice_number:
        return None
    number = invoice.invoice_number.strip()
    if len(number) <= DOC_NUMBER_MAX:
        return number
    truncated = number[-DOC_NUMBER_MAX:]
    log.info(
        "qbo.doc_number_truncated",
        invoice_id=str(invoice.id), original_length=len(number),
    )
    return truncated


def assert_balanced(payload: BillPayload, expected_total: Decimal) -> None:
    """The Bill's lines must sum to the invoice total we validated.

    QuickBooks derives `TotalAmt` from the lines, so a mapping bug here would
    post a Bill for an amount nobody approved. This is the last check before the
    money leaves our side of the fence, and it is cheap.
    """
    line_total = sum(
        (Decimal(str(line["Amount"])) for line in payload.body.get("Line", [])),
        start=Decimal("0"),
    )
    expected = expected_total.quantize(CENTS, rounding=ROUND_HALF_UP)

    if line_total != expected:
        raise QuickBooksError(
            f"Bill lines sum to {line_total} but the invoice total is {expected}. "
            "Refusing to post an unbalanced Bill.",
            details={"line_total": str(line_total), "expected": str(expected)},
        )

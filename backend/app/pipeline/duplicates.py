"""Content-level duplicate detection (PROJECT.md §8, rule V007).

There are two different duplicates in this system and conflating them is what
let a double-payable invoice through:

* **File duplicate (V008)** — byte-identical PDF. Caught at ingest by `sha256`
  (`pipeline/ingest.py`). Cheap, exact, and it stops the pipeline before a
  single token is spent.
* **Content duplicate (V007)** — *different* bytes, same invoice. A vendor
  re-sends the same bill as a fresh export, someone saves it from a different
  mail client, a scan is redone. The hash differs, so V008 cannot see it. Only
  the extracted vendor + invoice number can.

A content duplicate is therefore **undetectable until after extraction** — the
file has to be read before the system knows what is in it. What matters is what
happens next, and that is what this module exists for.

`invoice.uq_invoice_vendor_number` is a partial unique index on
`(vendor_id, invoice_number)`. It is a correct last line of defence, but it can
only ever express itself as an `IntegrityError` at flush time — which surfaced
as a dead-lettered `match_vendor` job, an invoice stranded with no vendor, and a
500 on every subsequent edit. The database must never be the thing that finds
this out.

So every write that could collide with that index asks here first:

* `handle_extract_invoice` — the earliest possible point, on the raw vendor
  string, so a duplicate stops before it costs a vendor match and a GL call.
* `handle_match_vendor` — exactly the tuple the index protects, checked before
  `vendor_id` is assigned.
* `PATCH /api/invoices/{id}` — so a reviewer pointing an invoice at a vendor
  that would collide gets a 409 that explains itself, not a 500.

The result is the same verdict the index would have reached, delivered as a
review task a human can act on.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import InvoiceStatus
from app.db.models import Invoice
from app.matching.vendor_matcher import normalise as normalise_vendor

# An invoice that was rejected or failed is not evidence of anything: the bill it
# described was never going to be paid, so a later copy is free to proceed. This
# mirrors the exclusion `validation/rules.py` already applies to V007.
_DISREGARDED = (InvoiceStatus.REJECTED, InvoiceStatus.FAILED)


def normalise_number(value: str | None) -> str:
    """Reduce an invoice number to its comparable core.

    `INV-10456`, `inv 10456` and `INV10456` are the same bill re-typed. Case and
    separators are formatting; the alphanumeric run is the identity.
    """
    if not value:
        return ""
    return "".join(ch for ch in value if ch.isalnum()).upper()


async def find_by_vendor_id(
    session: AsyncSession,
    *,
    invoice_id: uuid.UUID,
    vendor_id: uuid.UUID | None,
    invoice_number: str | None,
) -> Invoice | None:
    """The exact collision `uq_invoice_vendor_number` would raise on.

    Matched on the literal `invoice_number`, not the normalised one, precisely
    because this question is "would the index reject this write?". Answering a
    broader question here would block writes the database would have allowed.
    """
    if vendor_id is None or not invoice_number:
        return None

    return (
        await session.execute(
            select(Invoice)
            .where(
                Invoice.vendor_id == vendor_id,
                Invoice.invoice_number == invoice_number,
                Invoice.id != invoice_id,
            )
            .order_by(Invoice.created_at)
            .limit(1)
        )
    ).scalars().first()


async def find_by_vendor_raw(session: AsyncSession, invoice: Invoice) -> Invoice | None:
    """The pre-vendor-match check, on the extracted vendor string.

    Runs before a vendor has been resolved, so it compares normalised vendor
    descriptors instead of vendor ids: two copies of the same bill extract to the
    same `vendor_raw`, whatever the file around them looked like.

    Deliberately narrower than the index — it will not catch a duplicate that
    extracted a differently-worded vendor name. That case is caught a stage later
    by `find_by_vendor_id`, once both copies resolve to the same QuickBooks
    vendor. This one exists to stop the common case early, not to be exhaustive.
    """
    number = normalise_number(invoice.invoice_number)
    vendor_key = normalise_vendor(invoice.vendor_raw)
    if not number or not vendor_key:
        return None

    # Normalise the invoice number in SQL so the shortlist comes back small.
    # The vendor side cannot be pushed down — `normalise_vendor` strips processor
    # prefixes and canonicalises brands, which is Python, not SQL — but invoice
    # numbers are a closed enough space that this filter alone leaves a handful
    # of rows at most.
    normalised_column = func.upper(
        func.regexp_replace(Invoice.invoice_number, r"[^A-Za-z0-9]", "", "g")
    )

    candidates = (
        await session.execute(
            select(Invoice)
            .where(
                Invoice.id != invoice.id,
                Invoice.document_id != invoice.document_id,
                Invoice.invoice_number.is_not(None),
                Invoice.status.not_in([str(s) for s in _DISREGARDED]),
                normalised_column == number,
            )
            .order_by(Invoice.created_at)
        )
    ).scalars()

    for candidate in candidates:
        if normalise_vendor(candidate.vendor_raw) == vendor_key:
            return candidate
    return None


def describe(original: Invoice) -> str:
    """Reviewer-facing sentence naming the invoice this one duplicates."""
    return (
        f"Invoice {original.invoice_number!r} from "
        f"{original.vendor_raw or 'this vendor'} is already in LedgerLens "
        f"(status: {original.status}). Paying it again would double-pay the "
        "vendor, so this copy was stopped before it could be coded or pushed."
    )


def context(original: Invoice) -> dict[str, str | None]:
    return {
        "duplicate_of_invoice_id": str(original.id),
        "duplicate_of_document_id": str(original.document_id),
        "duplicate_of_status": str(original.status),
        "invoice_number": original.invoice_number,
        "vendor_raw": original.vendor_raw,
    }

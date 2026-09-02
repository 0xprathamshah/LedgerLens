"""Settle documents and batches whose status is stale, and re-file stuck duplicates.

Two fixed bugs left rows behind that no future run will touch:

1. **Batches stuck on `processing`.** The session runs with `autoflush=False`, so
   `_finalise_document` and `_refresh_batch_status` read the invoice and document
   statuses their own caller had just set *before* those writes reached the
   database. Every batch therefore stayed `processing` for ever, however cleanly
   it had finished. The stages now flush first; documents and batches that
   settled under the old code never will on their own.

2. **Invoices stranded by `uq_invoice_vendor_number`.** A content duplicate — the
   same bill re-exported, so a different sha256 — used to be discovered by
   Postgres refusing the `vendor_id` write. `match_vendor` retried five times,
   dead-lettered, and left the invoice with no vendor. The pipeline now checks
   before it writes and opens a `duplicate_invoice` review task instead; these
   are the invoices that never got one.

Both passes are idempotent and derive every decision from current row state, so
running it twice changes nothing the second time.

Usage (with the venv activated):
    python tools/reconcile_state.py            # report only, changes nothing
    python tools/reconcile_state.py --apply
"""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

# `_common` must be imported before anything under `app.` — importing it is what
# puts `backend/` on sys.path.
from _common import emit, field, heading, run
from app.db.enums import BatchStatus, DocumentStatus, InvoiceStatus, ReviewReason
from app.db.models import Batch, Document, Invoice, ReviewTask
from app.db.session import session_scope
from app.pipeline import duplicates
from app.pipeline.stages import halt_as_duplicate

_SETTLED_INVOICE = {InvoiceStatus.PUSHED, InvoiceStatus.REJECTED, InvoiceStatus.NEEDS_REVIEW}
_FULLY_DONE_INVOICE = {InvoiceStatus.PUSHED, InvoiceStatus.REJECTED}
_TERMINAL_DOCUMENT = {
    DocumentStatus.COMPLETED,
    DocumentStatus.FAILED,
    DocumentStatus.DUPLICATE,
    DocumentStatus.NEEDS_REVIEW,
}


async def _file_stuck_duplicates(session) -> list[dict[str, Any]]:
    """Give a `duplicate_invoice` review task to invoices that never got one."""
    stranded = list(
        (
            await session.execute(
                select(Invoice).where(
                    Invoice.vendor_id.is_(None),
                    Invoice.invoice_number.is_not(None),
                    # PUSHED already reached QuickBooks; REJECTED and FAILED are
                    # settled decisions. Re-opening any of them as a review task
                    # would overwrite an outcome someone is relying on.
                    Invoice.status.not_in(
                        [
                            str(InvoiceStatus.PUSHED),
                            str(InvoiceStatus.REJECTED),
                            str(InvoiceStatus.FAILED),
                        ]
                    ),
                )
            )
        ).scalars()
    )

    filed: list[dict[str, Any]] = []
    for invoice in stranded:
        original = await duplicates.find_by_vendor_raw(session, invoice)
        if original is None:
            continue

        existing = (
            await session.execute(
                select(ReviewTask).where(
                    ReviewTask.invoice_id == invoice.id,
                    ReviewTask.reason_code == ReviewReason.DUPLICATE_INVOICE,
                )
            )
        ).scalars().first()
        if existing is not None:
            continue

        filed.append(
            {
                "invoice_id": str(invoice.id),
                "invoice_number": invoice.invoice_number,
                "vendor_raw": invoice.vendor_raw,
                "duplicate_of": str(original.id),
                "status": str(invoice.status),
            }
        )
        await halt_as_duplicate(session, invoice, original)

    return filed


async def _settle_documents(session) -> list[dict[str, Any]]:
    """Complete documents whose invoices have all reached a settled status.

    `NEEDS_REVIEW` counts as settled — a human is the next actor, not the
    pipeline — so a document with a mix of pushed and needs-review invoices
    resolves to `NEEDS_REVIEW` rather than staying stuck forever. Same rule as
    `pipeline.stages.finalise_document`, which `open_review` did not call
    before this bug was fixed; this repairs the rows that bug left behind.
    """
    documents = list(
        (
            await session.execute(
                select(Document).where(Document.status.not_in([str(s) for s in _TERMINAL_DOCUMENT]))
            )
        ).scalars()
    )

    settled: list[dict[str, Any]] = []
    for document in documents:
        statuses = list(
            (
                await session.execute(
                    select(Invoice.status).where(Invoice.document_id == document.id)
                )
            ).scalars()
        )
        if not statuses or not all(s in _SETTLED_INVOICE for s in statuses):
            continue

        resolved = (
            DocumentStatus.COMPLETED
            if all(s in _FULLY_DONE_INVOICE for s in statuses)
            else DocumentStatus.NEEDS_REVIEW
        )
        settled.append(
            {
                "document_id": str(document.id),
                "filename": document.filename,
                "was": str(document.status),
                "now": str(resolved),
            }
        )
        document.status = resolved

    return settled


async def _settle_batches(session) -> list[dict[str, Any]]:
    """Roll settled documents up to their batch — the same rule the pipeline uses."""
    batches = list(
        (
            await session.execute(
                select(Batch).where(
                    Batch.status.in_([str(BatchStatus.PENDING), str(BatchStatus.PROCESSING)])
                )
            )
        ).scalars()
    )

    settled: list[dict[str, Any]] = []
    for batch in batches:
        statuses = list(
            (
                await session.execute(
                    select(Document.status).where(Document.batch_id == batch.id)
                )
            ).scalars()
        )
        if not statuses or not all(s in _TERMINAL_DOCUMENT for s in statuses):
            continue

        failed = sum(1 for s in statuses if s is DocumentStatus.FAILED)
        if failed == len(statuses):
            resolved = BatchStatus.FAILED
        elif failed or any(s is DocumentStatus.NEEDS_REVIEW for s in statuses):
            resolved = BatchStatus.COMPLETED_WITH_ERRORS
        else:
            resolved = BatchStatus.COMPLETED

        settled.append(
            {
                "batch_id": str(batch.id),
                "was": str(batch.status),
                "now": str(resolved),
                "documents": len(statuses),
            }
        )
        batch.status = resolved
        batch.completed_at = batch.completed_at or datetime.now(UTC)

    return settled


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="write the changes. Without it the tool only reports what it would do.",
    )
    args = parser.parse_args()

    # Every pass writes into the session; a dry run rolls the transaction back at
    # the end. Reporting from the same code path that would commit is the only
    # way the preview can show knock-on effects — a document only settles once
    # its duplicate is filed, and a batch only settles once its documents have.
    async with session_scope() as session:
        filed = await _file_stuck_duplicates(session)
        await session.flush()
        documents = await _settle_documents(session)
        await session.flush()
        batches = await _settle_batches(session)

        if not args.apply:
            await session.rollback()

    heading("reconcile" + ("" if args.apply else " (dry run — nothing written)"))
    field("duplicates filed", len(filed))
    field("documents completed", len(documents))
    field("batches settled", len(batches))

    emit({"duplicates_filed": filed, "documents": documents, "batches": batches})

    if not args.apply and (filed or documents or batches):
        print("\nRe-run with --apply to write these changes.")
    return 0


if __name__ == "__main__":
    run(main)

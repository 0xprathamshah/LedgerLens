"""Pipeline stage handlers (PROJECT.md §1, §11).

One handler per job type. Each stage:

* is **idempotent** — the queue is at-least-once, so a worker can die after doing
  the work but before marking the job done, and the handler will run again. Every
  handler therefore starts by checking whether its output already exists.
* **advances the document or invoice status**, which is the resumable checkpoint.
  A crash mid-batch resumes from the last completed stage; nothing reprocesses
  from scratch.
* **enqueues its successor in the same transaction** that commits its own result.
  There is no window where the work happened but the next stage was never
  scheduled.

    parse ──▶ segment ──▶ extract ──▶ match vendor ──▶ code GL ──▶ validate ──┐
                                                                              │
                              review queue ◀── (anything uncertain) ──────────┤
                                                                              │
                                             push to QuickBooks ◀── (clean) ──┘

Anything the system is not confident about calls `open_review()` and stops. That
is a normal outcome, not a failure: `NeedsReviewError` exists precisely so the
queue does not treat human escalation as something to retry.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import audit
from app.core.errors import PermanentError
from app.core.logging import get_logger
from app.db.enums import (
    BatchStatus,
    DocumentStatus,
    ExtractionMode,
    InvoiceStatus,
    JobType,
    ReviewReason,
    ReviewStatus,
)
from app.db.models import (
    Batch,
    Document,
    Invoice,
    InvoiceLineItem,
    QBOConnection,
    ReviewTask,
    Vendor,
    VendorCodingHistory,
)
from app.matching import gl_coder, vendor_matcher
from app.parsing import classify, llamaparse, pdf_utils, segmentation
from app.parsing.llamaparse import ParsedPage
from app.pipeline import duplicates
from app.pipeline import extract as extractor
from app.storage import get_storage
from app.validation import rules
from app.workers import queue

log = get_logger(__name__)

Handler = Callable[[AsyncSession, dict[str, Any]], Awaitable[None]]

# Statuses at or past which a stage has already done its work.
_PARSE_DONE = {
    DocumentStatus.PARSED, DocumentStatus.CLASSIFYING, DocumentStatus.SEGMENTING,
    DocumentStatus.SEGMENTED, DocumentStatus.EXTRACTING, DocumentStatus.EXTRACTED,
    DocumentStatus.COMPLETED,
}
_SEGMENT_DONE = {
    DocumentStatus.SEGMENTED, DocumentStatus.EXTRACTING, DocumentStatus.EXTRACTED,
    DocumentStatus.COMPLETED,
}


# ══════════════════════════════════════════════════════════════════════════════
# Shared helpers
# ══════════════════════════════════════════════════════════════════════════════
async def _get_document(session: AsyncSession, payload: dict[str, Any]) -> Document:
    document_id = uuid.UUID(payload["document_id"])
    document = await session.get(Document, document_id)
    if document is None:
        raise PermanentError(f"Document {document_id} no longer exists")
    return document


async def _get_invoice(session: AsyncSession, payload: dict[str, Any]) -> Invoice:
    invoice_id = uuid.UUID(payload["invoice_id"])
    invoice = await session.get(Invoice, invoice_id)
    if invoice is None:
        raise PermanentError(f"Invoice {invoice_id} no longer exists")
    return invoice


async def _document_bytes(document: Document) -> bytes:
    return await get_storage().get(document.storage_key)


async def active_realm_id(session: AsyncSession) -> str | None:
    connection = (
        await session.execute(
            select(QBOConnection)
            .where(QBOConnection.is_active.is_(True))
            .order_by(QBOConnection.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return connection.realm_id if connection else None


async def _pages_for_segmentation(
    session: AsyncSession, document: Document
) -> list[ParsedPage]:
    """Per-page text used to find invoice boundaries.

    Agentic OCR already produced Markdown, so we reuse it. The vision path has no
    Markdown, so we fall back to PyMuPDF's native text layer — free, instant, and
    entirely adequate for header/footer signals. A scanned PDF in vision mode
    yields almost nothing here, which segmentation correctly reads as "no
    evidence of multiple invoices".
    """
    if document.extraction_mode is ExtractionMode.AGENTIC_OCR:
        cached = await llamaparse.load_cached(session, document.sha256)
        if cached is not None:
            return cached.pages

    data = await _document_bytes(document)
    text_by_page = await pdf_utils.extract_text_by_page(data)
    from app.llm.token_budget import count_text_tokens

    return [
        ParsedPage(
            page_no=page_no,
            markdown=text,
            token_count=count_text_tokens(text),
        )
        for page_no, text in sorted(text_by_page.items())
    ]


async def open_review(
    session: AsyncSession,
    invoice: Invoice,
    *,
    reason: ReviewReason,
    detail: str,
    context: dict[str, Any] | None = None,
) -> ReviewTask:
    """Hand an invoice to a human. Idempotent per (invoice, reason).

    Re-running a stage must not pile up identical review tasks — the reviewer
    would see the same problem five times and have to dismiss it five times.
    """
    existing = (
        await session.execute(
            select(ReviewTask).where(
                ReviewTask.invoice_id == invoice.id,
                ReviewTask.reason_code == reason,
                ReviewTask.status.in_([ReviewStatus.OPEN, ReviewStatus.IN_PROGRESS]),
            )
        )
    ).scalars().first()

    if existing is not None:
        existing.detail = detail[:4000]
        existing.context = context or {}
        task = existing
    else:
        task = ReviewTask(
            invoice_id=invoice.id,
            reason_code=reason,
            detail=detail[:4000],
            context=context or {},
            status=ReviewStatus.OPEN,
        )
        session.add(task)

    previous = str(invoice.status)
    invoice.status = InvoiceStatus.NEEDS_REVIEW

    await audit.record_status_change(
        session,
        actor=audit.SYSTEM_ACTOR,
        entity_type="invoice",
        entity_id=invoice.id,
        old_status=previous,
        new_status=str(InvoiceStatus.NEEDS_REVIEW),
        detail={"reason": str(reason), "detail": detail[:200]},
    )

    log.info(
        "pipeline.review_opened",
        invoice_id=str(invoice.id), reason=str(reason), detail=detail[:120],
    )

    # A review escalation is a result, not work left in flight (PROJECT.md §11
    # marks `NeedsReviewError` as success for the same reason). Without this,
    # every review path except the duplicate one left its document stuck at an
    # intermediate status forever and the batch never left `processing` — a
    # progress dialog that never advances even though nothing was actually
    # still running.
    await finalise_document(session, invoice)
    return task


async def halt_as_duplicate(
    session: AsyncSession, invoice: Invoice, original: Invoice
) -> ReviewTask:
    """Stop a content duplicate and hand it to a human (PROJECT.md §8, V007).

    Not a failure and not a retry: the pipeline read the file, understood it, and
    concluded it must not be paid. The invoice keeps whatever it extracted so the
    reviewer can compare it against the original side by side; what it does *not*
    get is a vendor, a GL code, or a push.
    """
    task = await open_review(
        session,
        invoice,
        reason=ReviewReason.DUPLICATE_INVOICE,
        detail=duplicates.describe(original),
        context=duplicates.context(original),
    )

    document = await session.get(Document, invoice.document_id)
    if document is not None:
        # `duplicate_of_id` is deliberately left alone: it means "this file is
        # byte-identical to that one", which is what rule V008 reports, and this
        # file is not. The link to the original lives on the review task, where
        # it says the thing that is actually true.
        document.status = DocumentStatus.NEEDS_REVIEW
        document.error_code = "duplicate_invoice"
        document.error_message = duplicates.describe(original)[:4000]
        await _refresh_batch_status(session, document.batch_id)

    log.info(
        "pipeline.duplicate_invoice",
        invoice_id=str(invoice.id),
        duplicate_of=str(original.id),
        invoice_number=invoice.invoice_number,
        vendor=invoice.vendor_raw,
    )
    return task


async def _refresh_batch_status(session: AsyncSession, batch_id: uuid.UUID) -> None:
    """Roll per-document status up to the batch, so the UI can show progress."""
    batch = await session.get(Batch, batch_id)
    if batch is None:
        return

    # The session runs with `autoflush=False`, so the caller's pending
    # `document.status` write is still sitting in the identity map. Without this
    # flush the query below reads the *previous* status straight back out of the
    # database and the batch never leaves `processing`.
    await session.flush()

    statuses = list(
        (
            await session.execute(
                select(Document.status).where(Document.batch_id == batch_id)
            )
        ).scalars()
    )
    if not statuses:
        return

    terminal = {
        DocumentStatus.COMPLETED, DocumentStatus.FAILED,
        DocumentStatus.DUPLICATE, DocumentStatus.NEEDS_REVIEW,
    }
    if not all(status in terminal for status in statuses):
        batch.status = BatchStatus.PROCESSING
        return

    failed = sum(1 for s in statuses if s is DocumentStatus.FAILED)
    if failed == len(statuses):
        batch.status = BatchStatus.FAILED
    elif failed or any(s is DocumentStatus.NEEDS_REVIEW for s in statuses):
        batch.status = BatchStatus.COMPLETED_WITH_ERRORS
    else:
        batch.status = BatchStatus.COMPLETED
    batch.completed_at = datetime.now(UTC)


async def _fail_document(
    session: AsyncSession, document: Document, *, code: str, message: str
) -> None:
    document.status = DocumentStatus.FAILED
    document.error_code = code[:64]
    document.error_message = message[:4000]
    await _refresh_batch_status(session, document.batch_id)


# ══════════════════════════════════════════════════════════════════════════════
# Stage 3 — Parse
# ══════════════════════════════════════════════════════════════════════════════
async def handle_parse_document(session: AsyncSession, payload: dict[str, Any]) -> None:
    document = await _get_document(session, payload)

    if document.status in _PARSE_DONE:
        log.debug("parse.already_done", document_id=str(document.id))
        await _enqueue_classify(session, document)
        return

    if document.status is DocumentStatus.DUPLICATE:
        return

    document.status = DocumentStatus.PARSING

    if document.extraction_mode is ExtractionMode.AGENTIC_OCR:
        data = await _document_bytes(document)
        result = await llamaparse.parse(
            session, sha256=document.sha256, data=data, filename=document.filename
        )
        document.page_count = result.page_count
        log.info(
            "parse.complete",
            document_id=str(document.id), pages=result.page_count,
            cached=result.from_cache, credits=result.credits_used,
        )
    else:
        # The vision path does no OCR: pages go to the model as images. We still
        # confirm the PDF is readable and record the page count here so the rest
        # of the pipeline is mode-agnostic.
        data = await _document_bytes(document)
        info = await pdf_utils.inspect(data)
        document.page_count = info.page_count
        log.info("parse.vision_skipped", document_id=str(document.id), pages=info.page_count)

    document.status = DocumentStatus.PARSED
    await _enqueue_classify(session, document)


async def _enqueue_classify(session: AsyncSession, document: Document) -> None:
    await queue.enqueue(
        session,
        JobType.CLASSIFY_DOCUMENT,
        {"document_id": str(document.id)},
        dedupe_key=f"classify:{document.id}",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 3a — Classify (is this even an invoice?)
# ══════════════════════════════════════════════════════════════════════════════
# Statuses reached only once classification has already passed and segmentation
# has taken over — used the same way `_PARSE_DONE`/`_SEGMENT_DONE` guard their
# own stages against a redundant re-run.
_CLASSIFY_DONE = {
    DocumentStatus.SEGMENTING, DocumentStatus.SEGMENTED,
    DocumentStatus.EXTRACTING, DocumentStatus.EXTRACTED, DocumentStatus.COMPLETED,
}


async def handle_classify_document(session: AsyncSession, payload: dict[str, Any]) -> None:
    """Reject a PDF that is not an invoice before segmentation and extraction
    spend anything on it. See `app.parsing.classify` for the sampling and the
    LLM call; a document longer than `classify.DIRECT_SAMPLE_THRESHOLD` pages is
    judged from its first, middle and last page rather than the whole thing.
    """
    document = await _get_document(session, payload)

    if document.status in _CLASSIFY_DONE:
        log.debug("classify.already_done", document_id=str(document.id))
        await _enqueue_segment(session, document)
        return

    if document.status in (
        DocumentStatus.FAILED, DocumentStatus.NEEDS_REVIEW, DocumentStatus.DUPLICATE,
    ):
        return

    document.status = DocumentStatus.CLASSIFYING
    pages = await _pages_for_segmentation(session, document)
    if not pages:
        await _fail_document(
            session, document, code="no_pages", message="The document has no readable pages."
        )
        return

    outcome = await classify.classify(session, pages, document_id=document.id)

    if not outcome.is_invoice:
        await _fail_document(
            session,
            document,
            code="not_an_invoice",
            message=outcome.reason or "This document does not look like an invoice.",
        )
        log.info(
            "classify.rejected",
            document_id=str(document.id),
            confidence=round(outcome.confidence, 2),
            pages_sampled=outcome.pages_sampled,
        )
        return

    document.status = DocumentStatus.PARSED
    await _enqueue_segment(session, document)


async def _enqueue_segment(session: AsyncSession, document: Document) -> None:
    await queue.enqueue(
        session,
        JobType.SEGMENT_DOCUMENT,
        {"document_id": str(document.id)},
        dedupe_key=f"segment:{document.id}",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 3b — Segment
# ══════════════════════════════════════════════════════════════════════════════
async def handle_segment_document(session: AsyncSession, payload: dict[str, Any]) -> None:
    document = await _get_document(session, payload)

    if document.status in _SEGMENT_DONE:
        log.debug("segment.already_done", document_id=str(document.id))
        await _enqueue_extractions(session, document)
        return

    document.status = DocumentStatus.SEGMENTING
    pages = await _pages_for_segmentation(session, document)

    if not pages:
        await _fail_document(
            session, document, code="no_pages", message="The document has no readable pages."
        )
        return

    outcome = await segmentation.segment(session, pages, document_id=document.id)

    # Idempotency: a re-run must not create a second set of invoices.
    existing = list(
        (
            await session.execute(select(Invoice).where(Invoice.document_id == document.id))
        ).scalars()
    )
    by_range = {(inv.page_start, inv.page_end): inv for inv in existing}

    created: list[Invoice] = []
    for segment in outcome.segments:
        invoice = by_range.get((segment.page_start, segment.page_end))
        if invoice is None:
            invoice = Invoice(
                document_id=document.id,
                page_start=segment.page_start,
                page_end=segment.page_end,
                invoice_number=segment.invoice_number,
                extraction_mode=document.extraction_mode,
                status=InvoiceStatus.EXTRACTED,
            )
            session.add(invoice)
            created.append(invoice)

    await session.flush()
    document.status = DocumentStatus.SEGMENTED

    log.info(
        "segment.complete",
        document_id=str(document.id),
        result=outcome.describe(),
        created=len(created),
    )

    if outcome.needs_review:
        # Low-confidence segmentation escalates the whole document with a page
        # range for a human to correct (PROJECT.md §5.2a).
        for invoice in created or existing:
            await open_review(
                session,
                invoice,
                reason=ReviewReason.SEGMENTATION_UNCERTAIN,
                detail=(
                    f"Could not confidently split this {len(pages)}-page PDF into "
                    f"invoices ({outcome.reason}). Confirm the page ranges."
                ),
                context={
                    "page_count": len(pages),
                    "proposed": [
                        {"page_start": s.page_start, "page_end": s.page_end,
                         "invoice_number": s.invoice_number, "confidence": s.confidence}
                        for s in outcome.segments
                    ],
                    "method": outcome.method,
                },
            )
        return

    await _enqueue_extractions(session, document)


async def _enqueue_extractions(session: AsyncSession, document: Document) -> None:
    invoices = list(
        (
            await session.execute(select(Invoice).where(Invoice.document_id == document.id))
        ).scalars()
    )
    for invoice in invoices:
        if invoice.status is InvoiceStatus.EXTRACTED and invoice.total is None:
            await queue.enqueue(
                session,
                JobType.EXTRACT_INVOICE,
                {"invoice_id": str(invoice.id)},
                dedupe_key=f"extract:{invoice.id}",
            )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 4 — Extract
# ══════════════════════════════════════════════════════════════════════════════
async def handle_extract_invoice(session: AsyncSession, payload: dict[str, Any]) -> None:
    invoice = await _get_invoice(session, payload)

    # Idempotency: a completed extraction has a total and line items.
    if invoice.total is not None and invoice.status is not InvoiceStatus.EXTRACTED:
        log.debug("extract.already_done", invoice_id=str(invoice.id))
        await _enqueue_vendor_match(session, invoice)
        return

    document = await session.get(Document, invoice.document_id)
    if document is None:
        raise PermanentError("The invoice's document no longer exists")

    document.status = DocumentStatus.EXTRACTING
    page_numbers = list(range(invoice.page_start, invoice.page_end + 1))

    if document.extraction_mode is ExtractionMode.AGENTIC_OCR:
        parsed = await llamaparse.load_cached(session, document.sha256)
        if parsed is None:
            data = await _document_bytes(document)
            parsed = await llamaparse.parse(
                session, sha256=document.sha256, data=data, filename=document.filename
            )
        pages = extractor.markdown_pages(parsed.pages, page_numbers)
    else:
        from app.core.config import settings

        data = await _document_bytes(document)
        pages = await extractor.vision_pages(
            data, page_numbers, model=settings.openrouter_primary_model
        )

    outcome = await extractor.extract(
        session,
        pages,
        mode=document.extraction_mode,
        document_id=document.id,
        invoice_id=invoice.id,
    )

    _apply_extraction(invoice, outcome)
    await _replace_line_items(session, invoice, outcome)
    await session.flush()

    if outcome.needs_review and outcome.review_reason is not None:
        await open_review(
            session,
            invoice,
            reason=outcome.review_reason,
            detail=outcome.review_detail,
            context={"conflicts": outcome.conflicts, "oversized_pages": outcome.oversized_pages},
        )
        return

    document.status = DocumentStatus.EXTRACTED
    log.info(
        "extract.complete",
        invoice_id=str(invoice.id),
        vendor=invoice.vendor_raw,
        total=str(invoice.total),
        lines=len(outcome.invoice.line_items),
        chunks=outcome.chunk_count,
    )

    # The earliest point at which a content duplicate is knowable: a re-exported
    # copy of an invoice already in the system has a different sha256, so ingest
    # let it through, and only now is there a vendor and an invoice number to
    # compare. Stopping here means the duplicate never costs a vendor match, a GL
    # call or a QuickBooks bill (PROJECT.md §8, V007).
    original = await duplicates.find_by_vendor_raw(session, invoice)
    if original is not None:
        await halt_as_duplicate(session, invoice, original)
        return

    await _enqueue_vendor_match(session, invoice)


def _apply_extraction(invoice: Invoice, outcome: extractor.ExtractionOutcome) -> None:
    data = outcome.invoice
    invoice.vendor_raw = data.vendor_name
    # Segmentation may already have found the number; only overwrite when the
    # extractor actually produced one.
    invoice.invoice_number = data.invoice_number or invoice.invoice_number
    invoice.invoice_date = data.invoice_date
    invoice.due_date = data.due_date
    invoice.currency = data.currency
    invoice.subtotal = data.subtotal
    invoice.tax = data.tax
    invoice.shipping = data.shipping
    invoice.discount = data.discount
    invoice.total = data.total
    invoice.po_number = data.po_number
    invoice.memo = data.memo
    invoice.extraction_model = outcome.model
    invoice.chunk_count = outcome.chunk_count
    invoice.raw_json = outcome.raw_json


async def _replace_line_items(
    session: AsyncSession, invoice: Invoice, outcome: extractor.ExtractionOutcome
) -> None:
    """Replace line items wholesale.

    Re-extraction must converge, not accumulate. Deleting and re-inserting is the
    only way to guarantee that when the model returns a different number of lines
    than last time.
    """
    existing = list(
        (
            await session.execute(
                select(InvoiceLineItem).where(InvoiceLineItem.invoice_id == invoice.id)
            )
        ).scalars()
    )
    for row in existing:
        await session.delete(row)
    await session.flush()

    for item in outcome.invoice.line_items:
        session.add(
            InvoiceLineItem(
                invoice_id=invoice.id,
                line_no=item.line_no,
                page_no=item.page_no,
                description=item.description,
                quantity=item.quantity,
                unit_price=item.unit_price,
                amount=item.amount,
            )
        )


async def _enqueue_vendor_match(session: AsyncSession, invoice: Invoice) -> None:
    await queue.enqueue(
        session,
        JobType.MATCH_VENDOR,
        {"invoice_id": str(invoice.id)},
        dedupe_key=f"vendor:{invoice.id}",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 5 — Vendor match
# ══════════════════════════════════════════════════════════════════════════════
async def handle_match_vendor(session: AsyncSession, payload: dict[str, Any]) -> None:
    invoice = await _get_invoice(session, payload)

    if invoice.vendor_id is not None:
        log.debug("vendor.already_matched", invoice_id=str(invoice.id))
        await _enqueue_gl(session, invoice)
        return

    realm_id = await active_realm_id(session)
    if realm_id is None:
        await open_review(
            session,
            invoice,
            reason=ReviewReason.VENDOR_NOT_FOUND,
            detail="No QuickBooks company is connected, so vendors cannot be matched.",
        )
        return

    invoice.status = InvoiceStatus.VENDOR_MATCHING
    match = await vendor_matcher.match_vendor(
        session, realm_id=realm_id, raw_name=invoice.vendor_raw
    )

    invoice.vendor_match_score = match.score
    invoice.vendor_match_candidates = match.candidates_json()

    if not match.is_auto:
        # Never auto-create a vendor (PROJECT.md §6).
        await open_review(
            session,
            invoice,
            reason=match.review_reason or ReviewReason.VENDOR_LOW_CONFIDENCE,
            detail=match.reason,
            context={"candidates": match.candidates_json(), "raw_name": match.raw_name},
        )
        return

    # Assigning the vendor is the write that can collide with
    # `uq_invoice_vendor_number`. Ask first: an unguarded assignment turns a
    # duplicate invoice into an IntegrityError, five wasted retries, a
    # dead-lettered job and an invoice stranded with no vendor at all.
    original = await duplicates.find_by_vendor_id(
        session,
        invoice_id=invoice.id,
        vendor_id=match.vendor_id,
        invoice_number=invoice.invoice_number,
    )
    if original is not None:
        await halt_as_duplicate(session, invoice, original)
        return

    invoice.vendor_id = match.vendor_id
    invoice.status = InvoiceStatus.VENDOR_MATCHED
    log.info(
        "vendor.matched",
        invoice_id=str(invoice.id), score=round(match.score, 3), reason=match.reason,
    )
    await _enqueue_gl(session, invoice)


async def _enqueue_gl(session: AsyncSession, invoice: Invoice) -> None:
    await queue.enqueue(
        session,
        JobType.CODE_GL,
        {"invoice_id": str(invoice.id)},
        dedupe_key=f"gl:{invoice.id}",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 6 — GL coding
# ══════════════════════════════════════════════════════════════════════════════
async def handle_code_gl(session: AsyncSession, payload: dict[str, Any]) -> None:
    invoice = await _get_invoice(session, payload)

    if invoice.gl_account_id is not None:
        log.debug("gl.already_coded", invoice_id=str(invoice.id))
        await _enqueue_validation(session, invoice)
        return

    realm_id = await active_realm_id(session)
    if realm_id is None:
        await open_review(
            session,
            invoice,
            reason=ReviewReason.GL_LOW_CONFIDENCE,
            detail="No QuickBooks company is connected, so the Chart of Accounts is unavailable.",
        )
        return

    invoice.status = InvoiceStatus.GL_CODING
    line_items = list(
        (
            await session.execute(
                select(InvoiceLineItem)
                .where(InvoiceLineItem.invoice_id == invoice.id)
                .order_by(InvoiceLineItem.line_no)
            )
        ).scalars()
    )
    vendor = await session.get(Vendor, invoice.vendor_id) if invoice.vendor_id else None

    coding = await gl_coder.code_invoice(
        session, invoice, line_items, realm_id=realm_id, vendor=vendor
    )

    invoice.gl_confidence = coding.confidence
    invoice.gl_reason = coding.reason

    if coding.per_line:
        by_line = {item.line_no: item for item in line_items}
        for line_no, account_id in coding.per_line.items():
            item = by_line.get(line_no)
            if item is not None:
                item.gl_account_id = account_id
                item.gl_confidence = coding.per_line_confidence.get(line_no)
                item.gl_reason = coding.per_line_reason.get(line_no)

    if not coding.auto_apply or coding.account_id is None:
        await open_review(
            session,
            invoice,
            reason=coding.review_reason or ReviewReason.GL_LOW_CONFIDENCE,
            detail=coding.reason,
            context={"confidence": coding.confidence, "source": coding.source},
        )
        return

    invoice.gl_account_id = coding.account_id
    invoice.status = InvoiceStatus.GL_CODED
    log.info(
        "gl.coded",
        invoice_id=str(invoice.id),
        confidence=round(coding.confidence, 3),
        source=coding.source,
    )
    await _enqueue_validation(session, invoice)


async def _enqueue_validation(session: AsyncSession, invoice: Invoice) -> None:
    await queue.enqueue(
        session,
        JobType.VALIDATE_INVOICE,
        {"invoice_id": str(invoice.id)},
        dedupe_key=f"validate:{invoice.id}",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 7 — Validate
# ══════════════════════════════════════════════════════════════════════════════
async def handle_validate_invoice(session: AsyncSession, payload: dict[str, Any]) -> None:
    invoice = await _get_invoice(session, payload)

    realm_id = await active_realm_id(session)
    invoice.status = InvoiceStatus.VALIDATING

    report = await rules.validate(session, invoice, realm_id=realm_id)

    if not report.passed:
        await open_review(
            session,
            invoice,
            reason=ReviewReason.VALIDATION_FAILED,
            detail=report.summary(),
            context={
                "errors": [
                    {"code": o.code, "message": o.message, "details": o.details}
                    for o in report.errors
                ],
                "warnings": [
                    {"code": o.code, "message": o.message} for o in report.warnings
                ],
            },
        )
        return

    invoice.status = InvoiceStatus.VALIDATED
    log.info(
        "validate.passed",
        invoice_id=str(invoice.id), warnings=len(report.warnings),
    )

    await queue.enqueue(
        session,
        JobType.PUSH_BILL,
        {"invoice_id": str(invoice.id)},
        dedupe_key=f"push:{invoice.id}",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Stage 8 — Push
# ══════════════════════════════════════════════════════════════════════════════
async def handle_push_bill(session: AsyncSession, payload: dict[str, Any]) -> None:
    from app.quickbooks import push as pusher

    invoice = await _get_invoice(session, payload)

    if invoice.status is InvoiceStatus.PUSHED:
        log.debug("push.already_done", invoice_id=str(invoice.id))
        return

    realm_id = await active_realm_id(session)
    if realm_id is None:
        raise PermanentError("No QuickBooks company is connected.")

    invoice.status = InvoiceStatus.PUSHING
    result = await pusher.push_invoice(session, invoice, realm_id=realm_id)

    if not result.succeeded:
        # A 6xxx business fault: QuickBooks understood us and refused. A human
        # needs to see exactly what it objected to (PROJECT.md §9).
        await open_review(
            session,
            invoice,
            reason=ReviewReason.QBO_REJECTED,
            detail=result.fault_message or "QuickBooks rejected this bill.",
            context={"fault_code": result.fault_code, "doc_number": result.doc_number},
        )
        return

    await _record_coding_history(session, invoice)
    await finalise_document(session, invoice)

    await audit.record(
        session,
        actor=audit.SYSTEM_ACTOR,
        action="invoice.pushed",
        entity_type="invoice",
        entity_id=invoice.id,
        after={
            "qbo_bill_id": result.qbo_bill_id,
            "doc_number": result.doc_number,
            "reconciled": result.already_existed,
        },
    )
    log.info(
        "push.complete",
        invoice_id=str(invoice.id), bill_id=result.qbo_bill_id,
        reconciled=result.already_existed,
    )


async def _record_coding_history(session: AsyncSession, invoice: Invoice) -> None:
    """Feed the GL history that powers the short-circuit (PROJECT.md §7).

    Only recorded on a successful push: a coding that never reached QuickBooks is
    not evidence of how this vendor is actually booked.
    """
    if invoice.vendor_id is None or invoice.gl_account_id is None:
        return

    already = (
        await session.execute(
            select(VendorCodingHistory).where(VendorCodingHistory.invoice_id == invoice.id)
        )
    ).scalars().first()
    if already is not None:
        return

    session.add(
        VendorCodingHistory(
            vendor_id=invoice.vendor_id,
            gl_account_id=invoice.gl_account_id,
            invoice_id=invoice.id,
            coded_at=datetime.now(UTC),
            coded_by=invoice.approved_by or audit.SYSTEM_ACTOR,
            was_human_correction=bool(invoice.approved_by),
        )
    )


async def finalise_document(session: AsyncSession, invoice: Invoice) -> None:
    """Mark the document settled once every invoice inside it has settled.

    "Settled" includes `NEEDS_REVIEW`: a human is the next actor and the
    pipeline has nothing further to do until they act, same reasoning as
    `NeedsReviewError` counting as worker success. A document is only ever
    marked `COMPLETED` when *every* invoice inside it actually pushed (or was
    rejected) — one invoice still needing review keeps the whole document (and
    therefore the batch) at `NEEDS_REVIEW`, not a false `COMPLETED`.
    """
    document = await session.get(Document, invoice.document_id)
    if document is None:
        return

    # Same `autoflush=False` trap as `_refresh_batch_status`: the caller has just
    # set `invoice.status` in memory, and this query would otherwise read the old
    # value and decide the document is still in flight.
    await session.flush()

    statuses = list(
        (
            await session.execute(
                select(Invoice.status).where(Invoice.document_id == document.id)
            )
        ).scalars()
    )
    settled = {InvoiceStatus.PUSHED, InvoiceStatus.REJECTED, InvoiceStatus.NEEDS_REVIEW}
    if not all(status in settled for status in statuses):
        return

    fully_done = {InvoiceStatus.PUSHED, InvoiceStatus.REJECTED}
    document.status = (
        DocumentStatus.COMPLETED
        if all(status in fully_done for status in statuses)
        else DocumentStatus.NEEDS_REVIEW
    )
    await _refresh_batch_status(session, document.batch_id)


# ══════════════════════════════════════════════════════════════════════════════
# Maintenance — QuickBooks master sync
# ══════════════════════════════════════════════════════════════════════════════
async def handle_sync_qbo_masters(session: AsyncSession, payload: dict[str, Any]) -> None:
    from app.quickbooks import sync

    realm_id = payload.get("realm_id") or await active_realm_id(session)
    if realm_id is None:
        raise PermanentError("No QuickBooks company is connected.")

    if payload.get("full"):
        report = await sync.full_sync(session, realm_id=realm_id)
    else:
        report = await sync.incremental_sync(session, realm_id=realm_id)

    await sync.sync_company_profile(session, realm_id=realm_id)
    log.info("sync.complete", realm_id=realm_id, summary=report.summary())


# ══════════════════════════════════════════════════════════════════════════════
# Registry
# ══════════════════════════════════════════════════════════════════════════════
HANDLERS: dict[JobType, Handler] = {
    JobType.PARSE_DOCUMENT: handle_parse_document,
    JobType.CLASSIFY_DOCUMENT: handle_classify_document,
    JobType.SEGMENT_DOCUMENT: handle_segment_document,
    JobType.EXTRACT_INVOICE: handle_extract_invoice,
    JobType.MATCH_VENDOR: handle_match_vendor,
    JobType.CODE_GL: handle_code_gl,
    JobType.VALIDATE_INVOICE: handle_validate_invoice,
    JobType.PUSH_BILL: handle_push_bill,
    JobType.SYNC_QBO_MASTERS: handle_sync_qbo_masters,
}


def get_handler(job_type: JobType) -> Handler:
    handler = HANDLERS.get(job_type)
    if handler is None:
        raise PermanentError(f"No handler registered for job type {job_type}")
    return handler


async def resume_invoice(session: AsyncSession, invoice: Invoice) -> None:
    """Re-enter the pipeline at the right stage after a human resolves a review.

    The stage is derived from what the invoice already has rather than from its
    status, so an invoice fixed by hand rejoins wherever it actually stands. Sets
    `invoice.status` to match the stage it is actually rejoining — a caller used
    to hardcode `VALIDATING` regardless of which branch ran here, so an invoice
    sent back for a fresh vendor match displayed as "Validating" until the job
    itself corrected it moments later.
    """
    if invoice.vendor_id is None:
        invoice.status = InvoiceStatus.VENDOR_MATCHING
        await _enqueue_vendor_match(session, invoice)
    elif invoice.gl_account_id is None:
        invoice.status = InvoiceStatus.GL_CODING
        await _enqueue_gl(session, invoice)
    else:
        invoice.status = InvoiceStatus.VALIDATING
        await _enqueue_validation(session, invoice)


__all__ = [
    "HANDLERS",
    "active_realm_id",
    "finalise_document",
    "get_handler",
    "halt_as_duplicate",
    "open_review",
    "resume_invoice",
]

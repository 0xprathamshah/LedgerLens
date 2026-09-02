"""Invoice read, edit, approve, reject, push (PROJECT.md §9, §10).

The edit path is where the learning loop closes (§6, §7). When a reviewer
corrects a vendor, that decision is written back as a `vendor_alias` so the same
messy descriptor is an exact hit forever after and never reaches the fuzzy
matcher again. When they correct a GL account, it becomes coding history that
feeds the next invoice from that vendor. The queue gets quieter the more it is
used, which only happens if every correction is captured.

Every mutation is audited (§10): who changed what, from what, to what.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response
from sqlalchemy import func, select

from app.api.deps import ApproverDep, CurrentUserDep, SessionDep
from app.api.schemas import (
    AccountRefOut,
    InvoiceDetailOut,
    InvoiceOut,
    InvoicePatch,
    LineItemOut,
    RejectRequest,
    ValidationResultOut,
    VendorRefOut,
)
from app.core import audit
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.enums import InvoiceStatus, JobType, ReviewReason, ReviewStatus
from app.db.models import (
    Document,
    GLAccount,
    Invoice,
    InvoiceLineItem,
    QBOPush,
    ReviewTask,
    ValidationResult,
    Vendor,
)
from app.matching.vendor_matcher import record_alias
from app.pipeline import duplicates, stages
from app.storage import get_storage
from app.workers import queue

log = get_logger(__name__)

router = APIRouter(prefix="/invoices", tags=["invoices"])

# Fields a reviewer may edit directly. Anything not listed is derived by the
# pipeline and must not be settable over the wire.
_EDITABLE_SCALARS = (
    "invoice_number", "invoice_date", "due_date", "currency",
    "subtotal", "tax", "shipping", "discount", "total", "memo",
)


@router.get("", response_model=list[InvoiceOut])
async def list_invoices(
    session: SessionDep,
    _user: CurrentUserDep,
    status: Annotated[str | None, Query()] = None,
    vendor_id: Annotated[uuid.UUID | None, Query()] = None,
    batch_id: Annotated[uuid.UUID | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[InvoiceOut]:
    query = select(Invoice).order_by(Invoice.created_at.desc()).limit(limit).offset(offset)

    if status:
        query = query.where(Invoice.status == status)
    if vendor_id:
        query = query.where(Invoice.vendor_id == vendor_id)
    if batch_id:
        query = query.join(Document, Document.id == Invoice.document_id).where(
            Document.batch_id == batch_id
        )
    if search:
        pattern = f"%{search.strip()}%"
        query = query.where(
            Invoice.invoice_number.ilike(pattern) | Invoice.vendor_raw.ilike(pattern)
        )

    return [
        InvoiceOut.model_validate(row, from_attributes=True)
        for row in (await session.execute(query)).scalars()
    ]


@router.get("/{invoice_id}", response_model=InvoiceDetailOut)
async def get_invoice(
    invoice_id: uuid.UUID, session: SessionDep, _user: CurrentUserDep
) -> InvoiceDetailOut:
    invoice = await _load(session, invoice_id)

    line_items = list(
        (
            await session.execute(
                select(InvoiceLineItem)
                .where(InvoiceLineItem.invoice_id == invoice_id)
                .order_by(InvoiceLineItem.line_no)
            )
        ).scalars()
    )
    validations = list(
        (
            await session.execute(
                select(ValidationResult)
                .where(ValidationResult.invoice_id == invoice_id)
                .order_by(ValidationResult.rule_code)
            )
        ).scalars()
    )
    vendor = await session.get(Vendor, invoice.vendor_id) if invoice.vendor_id else None
    account = (
        await session.get(GLAccount, invoice.gl_account_id) if invoice.gl_account_id else None
    )
    document = await session.get(Document, invoice.document_id)

    push = (
        await session.execute(
            select(QBOPush)
            .where(QBOPush.invoice_id == invoice_id, QBOPush.qbo_bill_id.is_not(None))
            .order_by(QBOPush.created_at.desc())
        )
    ).scalars().first()

    open_reasons = list(
        (
            await session.execute(
                select(ReviewTask.reason_code).where(
                    ReviewTask.invoice_id == invoice_id,
                    ReviewTask.status.in_([ReviewStatus.OPEN, ReviewStatus.IN_PROGRESS]),
                )
            )
        ).scalars()
    )

    duplicate_of = await _duplicate_of(session, invoice)

    return InvoiceDetailOut(
        **InvoiceOut.model_validate(invoice, from_attributes=True).model_dump(),
        filename=document.filename if document else None,
        line_items=[LineItemOut.model_validate(i, from_attributes=True) for i in line_items],
        validation_results=[
            ValidationResultOut(
                rule_code=v.rule_code,
                severity=str(v.severity),
                passed=v.passed,
                message=v.message,
                details=v.details or {},
            )
            for v in validations
        ],
        vendor=(
            VendorRefOut(
                id=vendor.id,
                display_name=vendor.display_name,
                qbo_vendor_id=vendor.qbo_vendor_id,
                currency=vendor.currency,
            )
            if vendor
            else None
        ),
        gl_account=(
            AccountRefOut(
                id=account.id,
                name=account.fully_qualified_name or account.name,
                qbo_account_id=account.qbo_account_id,
                acct_num=account.acct_num,
                account_type=account.account_type,
            )
            if account
            else None
        ),
        vendor_candidates=invoice.vendor_match_candidates or [],
        qbo_bill_id=push.qbo_bill_id if push else None,
        open_review_reasons=[str(r) for r in open_reasons],
        duplicate_of_invoice_id=duplicate_of,
    )


async def _duplicate_of(session, invoice: Invoice) -> uuid.UUID | None:
    """Which invoice this one duplicates, if any.

    Read from the open review task the pipeline wrote rather than recomputed, so
    the screen shows the invoice the decision was actually made against. Falls
    back to a live lookup for invoices that predate the review task — the ones
    stranded by the old `IntegrityError` path, which never got a task at all.

    Only **open** tasks count. Resolving or dismissing the duplicate task is how
    a reviewer says "these are two different bills that happen to share a
    number"; after that the banner should go and approval should proceed. The
    exact `(vendor_id, invoice_number)` collision is still refused — that one is
    the database's own rule, and no dismissal overrides it.
    """
    task = (
        await session.execute(
            select(ReviewTask)
            .where(
                ReviewTask.invoice_id == invoice.id,
                ReviewTask.reason_code == ReviewReason.DUPLICATE_INVOICE,
            )
            .order_by(ReviewTask.created_at.desc())
            .limit(1)
        )
    ).scalars().first()

    if task is not None:
        if task.status not in (ReviewStatus.OPEN, ReviewStatus.IN_PROGRESS):
            return None  # a reviewer has ruled on this already
        recorded = (task.context or {}).get("duplicate_of_invoice_id")
        return uuid.UUID(str(recorded)) if recorded else None

    # The fallback normalises invoice numbers in SQL, which no index can serve.
    # Restricted to the one shape that can be a stranded duplicate — extracted,
    # never given a vendor — so the ordinary detail page never pays for it.
    if invoice.vendor_id is not None or not invoice.invoice_number:
        return None

    original = await duplicates.find_by_vendor_raw(session, invoice)
    return original.id if original else None


@router.get("/{invoice_id}/file")
async def get_invoice_pdf(
    invoice_id: uuid.UUID, session: SessionDep, _user: CurrentUserDep
) -> Response:
    """Return the source PDF so the review UI can show it beside the extraction.

    Streamed through the API rather than handed out as a presigned URL: the
    object key is content-addressed and must not become a bearer token for the
    document.
    """
    invoice = await _load(session, invoice_id)
    document = await session.get(Document, invoice.document_id)
    if document is None:
        raise NotFoundError("The source document no longer exists")

    data = await get_storage().get(document.storage_key)
    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{document.filename}"',
            "Cache-Control": "private, max-age=300",
        },
    )


@router.patch("/{invoice_id}", response_model=InvoiceDetailOut)
async def update_invoice(
    invoice_id: uuid.UUID,
    patch: InvoicePatch,
    session: SessionDep,
    user: ApproverDep,
) -> InvoiceDetailOut:
    """Apply a reviewer's corrections and re-run validation.

    Re-validating is not optional: an edit changes the numbers the rules ran
    against, so the previous verdict no longer describes this invoice.
    """
    invoice = await _load(session, invoice_id)
    if invoice.status is InvoiceStatus.PUSHED:
        raise ConflictError("This invoice has already been pushed to QuickBooks.")

    before = _snapshot(invoice)
    changes: dict[str, Any] = {}

    for name in _EDITABLE_SCALARS:
        value = getattr(patch, name, None)
        if value is not None and getattr(invoice, name) != value:
            setattr(invoice, name, value)
            changes[name] = str(value)

    # ── Vendor correction: the learning loop (§6) ──
    if patch.vendor_id is not None and patch.vendor_id != invoice.vendor_id:
        vendor = await session.get(Vendor, patch.vendor_id)
        if vendor is None:
            raise ValidationError("That vendor does not exist.")
        invoice.vendor_id = vendor.id
        changes["vendor_id"] = str(vendor.id)

        if patch.learn_vendor_alias and invoice.vendor_raw:
            await record_alias(
                session,
                realm_id=vendor.realm_id,
                vendor_id=vendor.id,
                raw_name=invoice.vendor_raw,
                created_by=user.auth_user_id,
            )
            changes["alias_learned"] = invoice.vendor_raw

    # ── GL correction ──
    if patch.gl_account_id is not None and patch.gl_account_id != invoice.gl_account_id:
        account = await session.get(GLAccount, patch.gl_account_id)
        if account is None:
            raise ValidationError("That GL account does not exist.")
        invoice.gl_account_id = account.id
        # A human decision is certain by definition; the confidence field exists
        # to describe the model's uncertainty, not theirs.
        invoice.gl_confidence = 1.0
        invoice.gl_reason = f"Set by {user.display_name or user.auth_user_id}."
        changes["gl_account_id"] = str(account.id)

    if patch.line_items is not None:
        await _replace_line_items(session, invoice, patch.line_items)
        changes["line_items"] = len(patch.line_items)

    # `uq_invoice_vendor_number` is a partial unique index, and either of the two
    # edits above can now collide with it. Checked before the flush, because at
    # the flush it is an IntegrityError — a 500 with no CORS headers on it, which
    # the browser reports as "Failed to fetch" rather than as the conflict it is.
    if "vendor_id" in changes or "invoice_number" in changes:
        clash = await duplicates.find_by_vendor_id(
            session,
            invoice_id=invoice.id,
            vendor_id=invoice.vendor_id,
            invoice_number=invoice.invoice_number,
        )
        if clash is not None:
            raise ConflictError(
                f"Invoice {invoice.invoice_number!r} is already recorded against "
                f"this vendor (status: {clash.status}). Two bills with the same "
                "number from the same vendor would double-pay them — correct the "
                "invoice number, or reject this copy as a duplicate.",
                details={"existing_invoice_id": str(clash.id)},
            )

    await session.flush()

    # Re-run the rules against the corrected data.
    from app.validation import rules

    realm_id = await stages.active_realm_id(session)
    report = await rules.validate(session, invoice, realm_id=realm_id)

    if report.passed and invoice.status is InvoiceStatus.NEEDS_REVIEW:
        invoice.status = InvoiceStatus.VALIDATED

    await audit.record(
        session,
        actor=user.auth_user_id,
        action="invoice.edited",
        entity_type="invoice",
        entity_id=invoice.id,
        before=before,
        after={**changes, "validation": report.summary()},
    )

    log.info(
        "api.invoice_edited",
        invoice_id=str(invoice_id), user=user.auth_user_id,
        fields=list(changes), validation_passed=report.passed,
    )
    return await get_invoice(invoice_id, session, user)


async def _replace_line_items(
    session, invoice: Invoice, patched: list[Any]
) -> None:
    """Replace line items with the reviewer's version.

    Wholesale replacement, because a reviewer can delete a line the extractor
    invented, and a merge would have no way to express that.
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

    for index, item in enumerate(patched, start=1):
        session.add(
            InvoiceLineItem(
                invoice_id=invoice.id,
                line_no=item.line_no or index,
                page_no=item.page_no,
                description=item.description,
                quantity=item.quantity,
                unit_price=item.unit_price,
                amount=item.amount,
                gl_account_id=item.gl_account_id,
            )
        )


@router.post("/{invoice_id}/approve", response_model=InvoiceDetailOut)
async def approve_invoice(
    invoice_id: uuid.UUID, session: SessionDep, user: ApproverDep
) -> InvoiceDetailOut:
    """Approve an invoice and queue it for QuickBooks.

    Approval is refused while a blocking validation error stands. The reviewer
    must fix the data — approving around a failed arithmetic check is exactly
    the hole this system exists to close.
    """
    invoice = await _load(session, invoice_id)

    if invoice.status is InvoiceStatus.PUSHED:
        raise ConflictError("This invoice has already been pushed to QuickBooks.")

    blocking = list(
        (
            await session.execute(
                select(ValidationResult).where(
                    ValidationResult.invoice_id == invoice_id,
                    ValidationResult.passed.is_(False),
                    ValidationResult.severity == "error",
                )
            )
        ).scalars()
    )
    if blocking:
        raise ConflictError(
            "This invoice still fails "
            + ", ".join(v.rule_code for v in blocking)
            + ". Correct the data before approving."
        )

    # Said before "assign a vendor" and "assign a GL account", because a duplicate
    # never gets either — and being told to fill in fields on an invoice that must
    # not be paid at all is the wrong instruction.
    original = await _duplicate_of(session, invoice)
    if original is not None:
        raise ConflictError(
            "This invoice duplicates one already in LedgerLens. Approving it "
            "would pay the vendor twice — reject this copy instead, or correct "
            "the invoice number if the two are genuinely different bills.",
            details={"existing_invoice_id": str(original)},
        )

    if invoice.vendor_id is None:
        raise ConflictError("Assign a vendor before approving.")
    if invoice.gl_account_id is None:
        raise ConflictError("Assign a GL account before approving.")

    previous = str(invoice.status)
    invoice.status = InvoiceStatus.APPROVED
    invoice.approved_by = user.auth_user_id
    invoice.approved_at = datetime.now(UTC)

    await _close_open_reviews(session, invoice_id, user.auth_user_id, "approved")

    await queue.enqueue(
        session,
        JobType.PUSH_BILL,
        {"invoice_id": str(invoice_id)},
        dedupe_key=f"push:{invoice_id}",
        priority=50,  # human-approved work goes ahead of the background backlog
    )

    await audit.record_status_change(
        session,
        actor=user.auth_user_id,
        entity_type="invoice",
        entity_id=invoice_id,
        old_status=previous,
        new_status=str(InvoiceStatus.APPROVED),
    )

    log.info("api.invoice_approved", invoice_id=str(invoice_id), user=user.auth_user_id)
    return await get_invoice(invoice_id, session, user)


@router.post("/{invoice_id}/reject", response_model=InvoiceDetailOut)
async def reject_invoice(
    invoice_id: uuid.UUID,
    body: RejectRequest,
    session: SessionDep,
    user: ApproverDep,
) -> InvoiceDetailOut:
    invoice = await _load(session, invoice_id)
    if invoice.status is InvoiceStatus.PUSHED:
        raise ConflictError("This invoice has already been pushed to QuickBooks.")

    previous = str(invoice.status)
    invoice.status = InvoiceStatus.REJECTED
    invoice.memo = (invoice.memo or "") and invoice.memo

    await _close_open_reviews(session, invoice_id, user.auth_user_id, "rejected", body.reason)

    # A rejected invoice is settled. Without this the document — and with it the
    # whole batch — stays "processing" for ever, because nothing else was ever
    # going to run for this invoice again.
    await stages.finalise_document(session, invoice)

    await audit.record(
        session,
        actor=user.auth_user_id,
        action="invoice.rejected",
        entity_type="invoice",
        entity_id=invoice_id,
        before={"status": previous},
        after={"status": str(InvoiceStatus.REJECTED), "reason": body.reason},
    )

    log.info("api.invoice_rejected", invoice_id=str(invoice_id), user=user.auth_user_id)
    return await get_invoice(invoice_id, session, user)


@router.post("/{invoice_id}/retry", response_model=InvoiceDetailOut)
async def retry_invoice(
    invoice_id: uuid.UUID, session: SessionDep, user: ApproverDep
) -> InvoiceDetailOut:
    """Re-enter the pipeline at whichever stage this invoice actually needs."""
    invoice = await _load(session, invoice_id)
    if invoice.status is InvoiceStatus.PUSHED:
        raise ConflictError("This invoice has already been pushed to QuickBooks.")

    await stages.resume_invoice(session, invoice)
    await audit.record(
        session,
        actor=user.auth_user_id,
        action="invoice.retried",
        entity_type="invoice",
        entity_id=invoice_id,
        after={"status": str(invoice.status)},
    )
    return await get_invoice(invoice_id, session, user)


async def _close_open_reviews(
    session, invoice_id: uuid.UUID, actor: str, action: str, note: str | None = None
) -> None:
    tasks = list(
        (
            await session.execute(
                select(ReviewTask).where(
                    ReviewTask.invoice_id == invoice_id,
                    ReviewTask.status.in_([ReviewStatus.OPEN, ReviewStatus.IN_PROGRESS]),
                )
            )
        ).scalars()
    )
    for task in tasks:
        task.status = ReviewStatus.RESOLVED
        task.resolved_by = actor
        task.resolved_at = datetime.now(UTC)
        task.resolution = {"action": action, "note": note}


async def _load(session, invoice_id: uuid.UUID) -> Invoice:
    invoice = await session.get(Invoice, invoice_id)
    if invoice is None:
        raise NotFoundError(f"No invoice {invoice_id}")
    return invoice


def _snapshot(invoice: Invoice) -> dict[str, Any]:
    return {
        "status": str(invoice.status),
        "vendor_id": str(invoice.vendor_id) if invoice.vendor_id else None,
        "gl_account_id": str(invoice.gl_account_id) if invoice.gl_account_id else None,
        "total": str(invoice.total) if invoice.total is not None else None,
        "invoice_number": invoice.invoice_number,
    }


@router.get("/stats/summary")
async def invoice_stats(session: SessionDep, _user: CurrentUserDep) -> dict[str, Any]:
    """Counts by status plus total value pushed — the dashboard header."""
    rows = (
        await session.execute(select(Invoice.status, func.count(Invoice.id)).group_by(Invoice.status))
    ).all()

    pushed_total = (
        await session.execute(
            select(func.coalesce(func.sum(Invoice.total), 0)).where(
                Invoice.status == InvoiceStatus.PUSHED
            )
        )
    ).scalar_one()

    return {
        "by_status": {str(status): count for status, count in rows},
        "total_invoices": sum(count for _, count in rows),
        "pushed_value": str(Decimal(str(pushed_total))),
    }

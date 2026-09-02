"""Upload and batch progress (PROJECT.md §1 stages 1–2, §11).

Upload is handled **synchronously** so the user gets specific, per-file feedback
right away — "3 accepted, 1 skipped because it is not a PDF, 1 already
processed". Everything after ingest is queued.

Batch progress is streamed over SSE rather than polled. A 500-PDF batch takes
minutes; a progress bar that only moves when the user refreshes is not a progress
bar.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Query, Response, UploadFile
from sqlalchemy import func, select
from sse_starlette.sse import EventSourceResponse

from app.api.deps import ApproverDep, CurrentUserDep, SessionDep
from app.api.schemas import (
    BatchDetailOut,
    BatchOut,
    BatchProgressOut,
    DocumentOut,
    DocumentProgressOut,
    PreflightResponse,
    UploadResponse,
)
from app.core.config import settings
from app.core.errors import NotFoundError, ValidationError
from app.core.logging import get_logger
from app.db.enums import BatchStatus, ExtractionMode, InvoiceStatus
from app.db.models import Batch, Document, Invoice
from app.db.session import session_scope
from app.parsing.intake import IntakeResult, RejectedFile, process_upload
from app.pipeline import preflight
from app.pipeline.ingest import ingest

log = get_logger(__name__)

router = APIRouter(prefix="/batches", tags=["batches"])

# How often the SSE stream re-reads batch state.
_PROGRESS_INTERVAL_SECONDS = 2.0
# Per-document rows carried in each progress frame. A 500-PDF batch would
# otherwise push a very large payload every two seconds for the whole run; the
# modal only ever renders a scrolling list, and the counts stay exact regardless.
_PROGRESS_DOCUMENT_LIMIT = 100

# A staged file is addressed only by its content hash; anything else is a
# caller trying a path that is not one.
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
# Stop streaming after this long even if the batch never settles, so a stuck
# batch cannot pin a connection forever.
_PROGRESS_MAX_SECONDS = 3600


@router.post("", response_model=UploadResponse, status_code=201)
async def upload(
    session: SessionDep,
    user: ApproverDep,
    files: Annotated[
        list[UploadFile] | None, File(description="PDF files or a .zip of PDFs")
    ] = None,
    extraction_mode: Annotated[str | None, Form()] = None,
    staged: Annotated[
        str | None, Form(description="JSON array of sha256 values from a preflight")
    ] = None,
) -> UploadResponse:
    """Accept PDFs (or a zip of PDFs), dedupe them, and start the pipeline.

    Two ways in, one ingest path:

    * **`files`** — a direct multipart upload. Intake runs here.
    * **`staged`** — the hashes a `POST /api/batches/preflight` accepted. Those
      bytes are already stored, so the browser sends a list of hashes rather than
      the whole upload a second time.

    The staged path is **not** a shortcut past validation. Every staged file is
    re-read and re-run through intake and the dedupe gate, because the preflight
    that produced those hashes was a preview of this decision rather than a
    substitute for it — and minutes may have passed, in which case another batch
    may have processed the same PDF in between.

    One bad file never fails the batch: rejections are per-file and reported back
    with a reason the user can act on.
    """
    mode = _parse_mode(extraction_mode)

    if staged:
        refs = _staged_refs(staged)
        combined = await _read_staged(refs, user.auth_user_id)
        source_filename = refs[0].filename if len(refs) == 1 else None
    elif files:
        combined = await _read_upload(files)
        source_filename = files[0].filename if len(files) == 1 else None
        refs = []
    else:
        raise ValidationError("No files were uploaded.")

    if not combined.accepted and not combined.rejected:
        raise ValidationError("Nothing usable was found in the upload.")

    report = await ingest(
        session,
        combined,
        auth_user_id=user.auth_user_id,
        extraction_mode=mode,
        source_filename=source_filename,
    )

    if refs:
        # The bytes now live at their permanent content-addressed key, so the
        # staging copies are litter. Best effort — the batch is already committed
        # and a failed delete must not turn a successful upload into an error.
        await preflight.discard_staged(user.auth_user_id, [r.sha256 for r in refs])

    log.info(
        "api.upload",
        batch_id=str(report.batch_id),
        user=user.auth_user_id,
        queued=report.queued_count,
        rejected=len(report.rejected),
        via="staged" if staged else "direct",
    )
    return UploadResponse.model_validate(report.as_dict())


async def _read_upload(files: list[UploadFile]) -> IntakeResult:
    """Run intake over a multipart upload, enforcing the batch-wide limits."""
    if not files:
        raise ValidationError("No files were uploaded.")
    if len(files) > settings.max_files_per_batch:
        raise ValidationError(
            f"{len(files)} files exceeds the per-batch limit of "
            f"{settings.max_files_per_batch}."
        )

    combined = IntakeResult()
    total_bytes = 0

    for upload_file in files:
        data = await upload_file.read()
        total_bytes += len(data)
        if total_bytes > settings.max_batch_size_bytes:
            raise ValidationError(
                f"The upload exceeds the {settings.max_batch_size_mb} MB batch limit."
            )
        combined.merge(await process_upload(upload_file.filename or "unnamed", data))

    return combined


@dataclass(frozen=True, slots=True)
class _StagedRef:
    sha256: str
    filename: str


def _staged_refs(raw: str) -> list[_StagedRef]:
    """Parse and bound the `staged` field.

    Entries may be bare hashes or `{"sha256": ..., "filename": ...}` objects. The
    filename is worth carrying because staging cannot recover it: the key is the
    content hash, so two names for identical bytes are one stored object, and
    without the name the document would be filed under its own hash.
    """
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        raise ValidationError("`staged` must be a JSON array.") from None

    if not isinstance(parsed, list) or not parsed:
        raise ValidationError("`staged` must be a non-empty JSON array.")
    if len(parsed) > settings.max_files_per_batch:
        raise ValidationError(
            f"{len(parsed)} files exceeds the per-batch limit of "
            f"{settings.max_files_per_batch}."
        )

    refs: list[_StagedRef] = []
    for entry in parsed:
        sha256 = entry.get("sha256") if isinstance(entry, dict) else entry
        if not isinstance(sha256, str) or not _SHA256_RE.fullmatch(sha256):
            raise ValidationError("`staged` contains something that is not a sha256.")
        name = entry.get("filename") if isinstance(entry, dict) else None
        refs.append(_StagedRef(sha256=sha256, filename=name or f"{sha256[:12]}.pdf"))
    return refs


async def _read_staged(refs: list[_StagedRef], auth_user_id: str) -> IntakeResult:
    """Rebuild an `IntakeResult` from staged bytes, re-validating every file."""
    combined = IntakeResult()
    total_bytes = 0

    for ref in refs:
        try:
            data = await preflight.load_staged(auth_user_id, ref.sha256)
        except FileNotFoundError:
            # Staging expired, or a hash that was never this user's. Recorded as a
            # per-file rejection so one stale entry cannot fail the whole batch.
            combined.rejected.append(
                RejectedFile(
                    filename=ref.filename,
                    code="staging_expired",
                    reason=(
                        "This file was no longer held for review. Choose it again "
                        "to upload it."
                    ),
                )
            )
            continue

        total_bytes += len(data)
        if total_bytes > settings.max_batch_size_bytes:
            raise ValidationError(
                f"The upload exceeds the {settings.max_batch_size_mb} MB batch limit."
            )
        combined.merge(await process_upload(ref.filename, data))

    return combined


def _parse_mode(raw: str | None) -> ExtractionMode:
    if not raw:
        return ExtractionMode.LLM_VISION
    try:
        return ExtractionMode(raw)
    except ValueError:
        valid = ", ".join(m.value for m in ExtractionMode)
        raise ValidationError(f"Unknown extraction mode {raw!r}. Expected one of: {valid}.") from None


@router.post("/preflight", response_model=PreflightResponse)
async def preflight_upload(
    session: SessionDep,
    user: ApproverDep,
    files: Annotated[list[UploadFile], File(description="PDF files or a .zip of PDFs")],
    extraction_mode: Annotated[str | None, Form()] = None,
) -> PreflightResponse:
    """Report what an upload *would* do, and commit none of it.

    Same intake path as `POST /api/batches` — the same magic-byte sniff, the same
    zip-bomb screening, the same sha256 dedupe gate — so what the review modal
    promises is what the ingest will actually do. The difference is that nothing
    is written: no batch, no documents, no queued jobs, and no LLM call.

    The accepted bytes are staged (`pipeline/preflight.py`) so the modal can
    preview a PDF pulled out of a zip and so pressing *Proceed* re-sends a list of
    hashes rather than the whole upload a second time.
    """
    mode = _parse_mode(extraction_mode)
    combined = await _read_upload(files)

    report = await preflight.analyse(
        session,
        combined,
        auth_user_id=user.auth_user_id,
        extraction_mode=mode,
    )

    log.info(
        "api.preflight",
        user=user.auth_user_id,
        ready=len(report.ready),
        duplicates=len(report.duplicates),
        rejected=len(report.rejected),
    )
    return PreflightResponse.model_validate(report.as_dict())


@router.get("/preflight/{sha256}/file")
async def preflight_file(
    sha256: str, _session: SessionDep, user: ApproverDep
) -> Response:
    """Stream one staged PDF so the review modal can preview it.

    Scoped to the caller: the storage key embeds their user id, so a hash from
    somebody else's upload simply is not found. Never cached — a staged object is
    short-lived and its hash may be re-staged with different metadata around it.
    """
    if not _SHA256_RE.fullmatch(sha256):
        raise ValidationError("Not a valid file reference.")

    try:
        data = await preflight.load_staged(user.auth_user_id, sha256)
    except FileNotFoundError:
        raise NotFoundError(
            "This file is no longer staged. Close the dialog and choose the files again."
        ) from None

    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'inline; filename="preview.pdf"',
            "Cache-Control": "no-store",
        },
    )


@router.get("", response_model=list[BatchOut])
async def list_batches(
    session: SessionDep,
    _user: CurrentUserDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    status: Annotated[str | None, Query()] = None,
) -> list[BatchOut]:
    query = select(Batch).order_by(Batch.created_at.desc()).limit(limit).offset(offset)
    if status:
        query = query.where(Batch.status == status)

    batches = list((await session.execute(query)).scalars())
    counts = await _document_counts(session, [b.id for b in batches])

    return [
        BatchOut(
            **_batch_fields(batch),
            counts_by_status=counts.get(batch.id, {}),
        )
        for batch in batches
    ]


@router.get("/{batch_id}", response_model=BatchDetailOut)
async def get_batch(
    batch_id: uuid.UUID, session: SessionDep, _user: CurrentUserDep
) -> BatchDetailOut:
    batch = await session.get(Batch, batch_id)
    if batch is None:
        raise NotFoundError(f"No batch {batch_id}")

    documents = list(
        (
            await session.execute(
                select(Document)
                .where(Document.batch_id == batch_id)
                .order_by(Document.created_at)
            )
        ).scalars()
    )

    invoice_counts = dict(
        (
            await session.execute(
                select(Invoice.document_id, func.count(Invoice.id))
                .where(Invoice.document_id.in_([d.id for d in documents] or [uuid.uuid4()]))
                .group_by(Invoice.document_id)
            )
        ).all()
    )

    counts = await _document_counts(session, [batch_id])

    return BatchDetailOut(
        **_batch_fields(batch),
        counts_by_status=counts.get(batch_id, {}),
        documents=[
            DocumentOut(
                id=d.id,
                batch_id=d.batch_id,
                filename=d.filename,
                page_count=d.page_count,
                byte_size=d.byte_size,
                status=str(d.status),
                extraction_mode=str(d.extraction_mode),
                error_code=d.error_code,
                error_message=d.error_message,
                duplicate_of_id=d.duplicate_of_id,
                invoice_count=invoice_counts.get(d.id, 0),
                created_at=d.created_at,
            )
            for d in documents
        ],
    )


@router.get("/{batch_id}/events")
async def batch_events(batch_id: uuid.UUID, session: SessionDep, _user: CurrentUserDep):
    """Stream batch progress as Server-Sent Events until the batch settles.

    Each tick opens its own short-lived session. Holding one open for the life of
    the stream would pin a database connection per watching browser tab, which is
    how a handful of dashboards exhaust the pool.
    """
    batch = await session.get(Batch, batch_id)
    if batch is None:
        raise NotFoundError(f"No batch {batch_id}")

    async def publisher():
        elapsed = 0.0
        last_payload: str | None = None

        while elapsed < _PROGRESS_MAX_SECONDS:
            async with session_scope() as scoped:
                progress = await _progress(scoped, batch_id)

            if progress is None:
                break

            payload = json.dumps(progress.model_dump(mode="json"))
            # Only emit on change: a quiet batch should not push identical
            # frames at a browser every two seconds.
            if payload != last_payload:
                yield {"event": "progress", "data": payload}
                last_payload = payload

            if progress.is_complete:
                yield {"event": "complete", "data": payload}
                return

            await asyncio.sleep(_PROGRESS_INTERVAL_SECONDS)
            elapsed += _PROGRESS_INTERVAL_SECONDS

        yield {"event": "timeout", "data": json.dumps({"batch_id": str(batch_id)})}

    return EventSourceResponse(publisher())


async def _progress(session, batch_id: uuid.UUID) -> BatchProgressOut | None:
    batch = await session.get(Batch, batch_id)
    if batch is None:
        return None

    counts = (await _document_counts(session, [batch_id])).get(batch_id, {})

    invoice_rows = (
        await session.execute(
            select(Invoice.status, func.count(Invoice.id))
            .join(Document, Document.id == Invoice.document_id)
            .where(Document.batch_id == batch_id)
            .group_by(Invoice.status)
        )
    ).all()
    by_invoice_status = {str(status): count for status, count in invoice_rows}

    documents = await _document_progress(session, batch_id)

    finished = batch.completed_at or datetime.now(UTC)
    started = batch.created_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)

    return BatchProgressOut(
        batch_id=batch_id,
        status=str(batch.status),
        document_count=batch.document_count,
        counts_by_status=counts,
        invoices_total=sum(by_invoice_status.values()),
        invoices_pushed=by_invoice_status.get(str(InvoiceStatus.PUSHED), 0),
        invoices_needing_review=by_invoice_status.get(str(InvoiceStatus.NEEDS_REVIEW), 0),
        is_complete=batch.status
        in (
            BatchStatus.COMPLETED,
            BatchStatus.COMPLETED_WITH_ERRORS,
            BatchStatus.FAILED,
        ),
        documents=documents,
        documents_truncated=batch.document_count > len(documents),
        # Wall-clock, from the batch row rather than from when the browser opened
        # the stream: reloading the page must not restart the timer.
        elapsed_seconds=max((finished - started).total_seconds(), 0.0),
    )


async def _document_progress(
    session, batch_id: uuid.UUID
) -> list[DocumentProgressOut]:
    """Per-document rows for the live progress modal.

    Ordered by creation so the list never reshuffles under the reader as statuses
    change — a row jumping position mid-run reads as a different file.
    """
    rows = list(
        (
            await session.execute(
                select(Document)
                .where(Document.batch_id == batch_id)
                .order_by(Document.created_at, Document.id)
                .limit(_PROGRESS_DOCUMENT_LIMIT)
            )
        ).scalars()
    )
    if not rows:
        return []

    invoice_counts = dict(
        (
            await session.execute(
                select(Invoice.document_id, func.count(Invoice.id))
                .where(Invoice.document_id.in_([d.id for d in rows]))
                .group_by(Invoice.document_id)
            )
        ).all()
    )

    return [
        DocumentProgressOut(
            id=d.id,
            filename=d.filename,
            status=str(d.status),
            page_count=d.page_count,
            invoice_count=invoice_counts.get(d.id, 0),
            error_message=d.error_message,
        )
        for d in rows
    ]


async def _document_counts(
    session, batch_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, int]]:
    if not batch_ids:
        return {}

    rows = (
        await session.execute(
            select(Document.batch_id, Document.status, func.count(Document.id))
            .where(Document.batch_id.in_(batch_ids))
            .group_by(Document.batch_id, Document.status)
        )
    ).all()

    out: dict[uuid.UUID, dict[str, int]] = {}
    for batch_id, status, count in rows:
        out.setdefault(batch_id, {})[str(status)] = count
    return out


def _batch_fields(batch: Batch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "source_filename": batch.source_filename,
        "status": str(batch.status),
        "extraction_mode": str(batch.extraction_mode),
        "document_count": batch.document_count,
        "created_at": batch.created_at,
        "completed_at": batch.completed_at,
        "rejected_files": batch.rejected_files or [],
    }

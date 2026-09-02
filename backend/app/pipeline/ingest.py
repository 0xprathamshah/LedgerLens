"""Batch ingest — stages 1 and 2 (PROJECT.md §1).

Takes validated `IntakeFile`s, stores the bytes, writes `document` rows, and
enqueues the first pipeline stage.

**Duplicate handling (stage 2).** `sha256` is the authoritative key; `md5` is
stored alongside because the original brief asked for it, and is useful for
interop, but MD5 collisions are cheap to construct and this gate decides whether
a vendor gets paid twice.

The rule the brief sets out, implemented literally:

* Already **successfully processed** -> warn, link to the existing document, stop.
* Previously **failed** -> allow reprocessing. A transient parse failure should
  not permanently blacklist a file the user is entitled to retry.

Ingest itself is synchronous with the upload request so the user gets immediate,
specific feedback about what was accepted and what was skipped. Everything after
this point is queued.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import audit
from app.core.logging import get_logger
from app.db.enums import BatchStatus, DocumentStatus, ExtractionMode, JobType
from app.db.models import Batch, Document
from app.parsing.intake import IntakeFile, IntakeResult, RejectedFile
from app.storage import build_key, get_storage, hash_bytes
from app.workers import queue

log = get_logger(__name__)

# A document is a duplicate worth blocking only if the earlier copy got somewhere.
# A failed run left nothing of value, so the file may be retried.
#
# Public because `pipeline/preflight.py` shows the user this same verdict before
# anything is committed. A second copy of the rule would drift, and the modal
# would promise an outcome the ingest then contradicts.
REPROCESSABLE = {DocumentStatus.FAILED, DocumentStatus.DUPLICATE}


@dataclass(slots=True)
class IngestedDocument:
    document_id: uuid.UUID
    filename: str
    page_count: int
    is_duplicate: bool = False
    duplicate_of_id: uuid.UUID | None = None
    message: str = ""


@dataclass(slots=True)
class IngestReport:
    batch_id: uuid.UUID
    documents: list[IngestedDocument] = field(default_factory=list)
    rejected: list[RejectedFile] = field(default_factory=list)

    @property
    def queued_count(self) -> int:
        return sum(1 for d in self.documents if not d.is_duplicate)

    @property
    def duplicate_count(self) -> int:
        return sum(1 for d in self.documents if d.is_duplicate)

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": str(self.batch_id),
            "queued": self.queued_count,
            "duplicates": self.duplicate_count,
            "rejected": len(self.rejected),
            "documents": [
                {
                    "document_id": str(d.document_id),
                    "filename": d.filename,
                    "page_count": d.page_count,
                    "is_duplicate": d.is_duplicate,
                    "duplicate_of_id": str(d.duplicate_of_id) if d.duplicate_of_id else None,
                    "message": d.message,
                }
                for d in self.documents
            ],
            "rejected_files": [r.as_dict() for r in self.rejected],
        }


async def create_batch(
    session: AsyncSession,
    *,
    auth_user_id: str,
    source_filename: str | None,
    extraction_mode: ExtractionMode,
    rejected: list[RejectedFile],
) -> Batch:
    batch = Batch(
        auth_user_id=auth_user_id,
        source_filename=source_filename,
        extraction_mode=extraction_mode,
        status=BatchStatus.PENDING,
        document_count=0,
        rejected_files=[r.as_dict() for r in rejected],
    )
    session.add(batch)
    await session.flush()
    return batch


async def ingest(
    session: AsyncSession,
    intake: IntakeResult,
    *,
    auth_user_id: str,
    extraction_mode: ExtractionMode,
    source_filename: str | None = None,
) -> IngestReport:
    """Store accepted files, create documents, enqueue the first stage."""
    batch = await create_batch(
        session,
        auth_user_id=auth_user_id,
        source_filename=source_filename,
        extraction_mode=extraction_mode,
        rejected=intake.rejected,
    )
    report = IngestReport(batch_id=batch.id, rejected=list(intake.rejected))

    for file in intake.accepted:
        ingested = await _ingest_one(
            session, file, batch=batch, extraction_mode=extraction_mode
        )
        report.documents.append(ingested)

    batch.document_count = len(report.documents)
    batch.status = (
        BatchStatus.PROCESSING if report.queued_count else BatchStatus.COMPLETED
    )

    await audit.record(
        session,
        actor=auth_user_id,
        action="batch.created",
        entity_type="batch",
        entity_id=batch.id,
        after={
            "document_count": batch.document_count,
            "queued": report.queued_count,
            "duplicates": report.duplicate_count,
            "rejected": len(report.rejected),
            "extraction_mode": str(extraction_mode),
        },
    )

    log.info(
        "ingest.batch_ready",
        batch_id=str(batch.id),
        queued=report.queued_count,
        duplicates=report.duplicate_count,
        rejected=len(report.rejected),
    )
    return report


async def _ingest_one(
    session: AsyncSession,
    file: IntakeFile,
    *,
    batch: Batch,
    extraction_mode: ExtractionMode,
) -> IngestedDocument:
    md5, sha256 = hash_bytes(file.data)

    existing = (
        await session.execute(select(Document).where(Document.sha256 == sha256))
    ).scalar_one_or_none()

    if existing is not None and existing.status not in REPROCESSABLE:
        # Stage 2: already processed. Record the attempt so the batch view shows
        # it, but do not queue any work.
        duplicate = Document(
            batch_id=batch.id,
            filename=file.filename,
            md5=md5,
            # sha256 is UNIQUE, so the duplicate row cannot carry the real hash.
            # A namespaced marker keeps the row insertable while remaining
            # obviously not a content hash to anyone reading the table.
            sha256=f"dup:{uuid.uuid4().hex[:59]}",
            byte_size=file.byte_size,
            page_count=file.page_count,
            storage_key=existing.storage_key,
            extraction_mode=extraction_mode,
            status=DocumentStatus.DUPLICATE,
            duplicate_of_id=existing.id,
            error_code="duplicate",
            error_message=f"Already processed as {existing.filename}.",
        )
        session.add(duplicate)
        await session.flush()

        log.info(
            "ingest.duplicate",
            filename=file.filename, sha256=sha256[:12], existing=str(existing.id),
        )
        return IngestedDocument(
            document_id=duplicate.id,
            filename=file.filename,
            page_count=file.page_count,
            is_duplicate=True,
            duplicate_of_id=existing.id,
            message=(
                f"This PDF was already processed on "
                f"{existing.created_at:%d %b %Y} as {existing.filename!r}."
            ),
        )

    if existing is not None:
        # A previous run failed. Reuse the row and let it run again rather than
        # tripping the unique constraint on sha256.
        existing.batch_id = batch.id
        existing.filename = file.filename
        existing.extraction_mode = extraction_mode
        existing.status = DocumentStatus.UPLOADED
        existing.error_code = None
        existing.error_message = None
        existing.page_count = file.page_count
        document = existing
        log.info("ingest.reprocessing_failed_document", document_id=str(existing.id))
    else:
        storage_key = build_key(
            batch_id=str(batch.id), sha256=sha256, filename=file.filename
        )
        await get_storage().put(storage_key, file.data)

        document = Document(
            batch_id=batch.id,
            filename=file.filename,
            md5=md5,
            sha256=sha256,
            byte_size=file.byte_size,
            page_count=file.page_count,
            storage_key=storage_key,
            extraction_mode=extraction_mode,
            status=DocumentStatus.UPLOADED,
        )
        session.add(document)

    await session.flush()

    # Enqueue transactionally with the row that justifies it: if this commit
    # rolls back, the job disappears with the document (PROJECT.md §11).
    await queue.enqueue(
        session,
        JobType.PARSE_DOCUMENT,
        {"document_id": str(document.id)},
        dedupe_key=f"parse:{document.id}",
    )

    return IngestedDocument(
        document_id=document.id,
        filename=file.filename,
        page_count=file.page_count,
    )

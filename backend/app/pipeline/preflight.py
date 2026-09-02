"""Look at an upload and report what would happen, without doing any of it.

The upload page opens a review modal before anything is committed, and this is
what fills it. Every file gets one of three verdicts:

* **ready** — a real PDF, not seen before. It will be processed and it will cost
  money, so the estimate is attached to it.
* **duplicate** — byte-for-byte identical to a PDF already processed, or to
  another file in this same upload. Skipped. This is the V008 gate (§8) run
  early, so the user sees it before paying rather than after.
* **rejected** — not a PDF, encrypted, empty, oversized, or a zip entry that
  failed the bomb/slip screening. Skipped.

Nothing here writes to the database. The only side effect is **staging**: the
bytes of every previewable file are stored under `staging/{user}/{sha256}` so the
review modal can show a PDF that came out of a zip, and so pressing *Proceed*
does not have to upload the same 50 MB again. `POST /api/batches` then ingests
straight from staging by hash.

**Why staged bytes are safe to trust on the way back in.** The proceed request
names files by sha256, and a caller could name any hash it likes. Two things make
that harmless: staging keys are scoped to the calling user, so one account cannot
reach another's bytes; and ingest re-reads the staged content and re-runs the
whole intake and dedupe path over it, so a hash pointing at a duplicate or a
non-PDF is refused exactly as it was here. The preflight verdict is a preview of
that decision, never a substitute for it.

**Staged bytes are litter, not state.** Nothing depends on them surviving. They
are deleted as soon as they are ingested; anything abandoned (the user closed the
modal) is left for a storage lifecycle rule on the `staging/` prefix, which is
also the only cleanup that works for S3 without listing the bucket.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.enums import ExtractionMode
from app.db.models import Document
from app.parsing.intake import IntakeFile, IntakeResult
from app.pipeline.cost_estimate import PageRate, page_rate
from app.pipeline.ingest import REPROCESSABLE
from app.storage import get_storage, hash_bytes

log = get_logger(__name__)

Verdict = Literal["ready", "duplicate", "rejected"]

# Dots are excluded, not just slashes. Stripping only `/` turns `../../etc` into
# `.._.._etc`, which cannot traverse anything on its own — but it leaves a `..`
# sitting in a path segment for the next component that normalises paths to find.
# The id is a JWT claim; there is no reason to keep any of it but the alphanum.
_UNSAFE_KEY_CHARS = re.compile(r"[^A-Za-z0-9_-]")


def staging_key(auth_user_id: str, sha256: str) -> str:
    """Where one staged file lives.

    Scoped by user because the proceed request names files by hash alone: without
    the scope, knowing (or guessing) a hash would be enough to pull another
    account's upload into your own batch.
    """
    owner = _UNSAFE_KEY_CHARS.sub("_", auth_user_id)[:128] or "anonymous"
    return f"staging/{owner}/{sha256}"


@dataclass(slots=True)
class PreflightFile:
    """One row in the review modal."""

    id: str
    filename: str
    verdict: Verdict
    byte_size: int
    source_archive: str | None = None
    sha256: str | None = None
    page_count: int | None = None
    estimated_cost_usd: Decimal | None = None
    code: str | None = None
    reason: str | None = None
    duplicate_of_document_id: uuid.UUID | None = None
    duplicate_of_filename: str | None = None
    duplicate_processed_at: datetime | None = None

    @property
    def previewable(self) -> bool:
        """Only a staged PDF can be opened in the preview modal."""
        return self.sha256 is not None and self.verdict in ("ready", "duplicate")

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "filename": self.filename,
            "verdict": self.verdict,
            "byte_size": self.byte_size,
            "source_archive": self.source_archive,
            "sha256": self.sha256,
            "page_count": self.page_count,
            "estimated_cost_usd": (
                str(self.estimated_cost_usd) if self.estimated_cost_usd is not None else None
            ),
            "code": self.code,
            "reason": self.reason,
            "duplicate_of_document_id": (
                str(self.duplicate_of_document_id) if self.duplicate_of_document_id else None
            ),
            "duplicate_of_filename": self.duplicate_of_filename,
            "duplicate_processed_at": (
                self.duplicate_processed_at.isoformat() if self.duplicate_processed_at else None
            ),
            "previewable": self.previewable,
        }


@dataclass(slots=True)
class PreflightReport:
    extraction_mode: ExtractionMode
    rate: PageRate
    files: list[PreflightFile] = field(default_factory=list)

    def _of(self, verdict: Verdict) -> list[PreflightFile]:
        return [f for f in self.files if f.verdict == verdict]

    @property
    def ready(self) -> list[PreflightFile]:
        return self._of("ready")

    @property
    def duplicates(self) -> list[PreflightFile]:
        return self._of("duplicate")

    @property
    def rejected(self) -> list[PreflightFile]:
        return self._of("rejected")

    @property
    def total_pages(self) -> int:
        return sum(f.page_count or 0 for f in self.ready)

    @property
    def estimated_cost_usd(self) -> Decimal:
        return self.rate.for_pages(self.total_pages)

    def as_dict(self) -> dict[str, Any]:
        return {
            "extraction_mode": str(self.extraction_mode),
            "files": [f.as_dict() for f in self.files],
            "totals": {
                "files": len(self.files),
                "ready": len(self.ready),
                "duplicates": len(self.duplicates),
                "rejected": len(self.rejected),
                "pages": self.total_pages,
                "bytes": sum(f.byte_size for f in self.files),
                "estimated_cost_usd": str(self.estimated_cost_usd),
            },
            "cost_basis": {
                "basis": self.rate.basis,
                "usd_per_page": str(self.rate.usd_per_page),
                "sample_documents": self.rate.sample_documents,
                "sample_pages": self.rate.sample_pages,
                "note": self.rate.note,
            },
            # The whole point of the modal: nothing has happened yet.
            "can_proceed": bool(self.ready),
            "staged_sha256": [f.sha256 for f in self.ready if f.sha256],
        }


async def analyse(
    session: AsyncSession,
    intake: IntakeResult,
    *,
    auth_user_id: str,
    extraction_mode: ExtractionMode,
) -> PreflightReport:
    """Classify every file in an upload and stage the previewable ones."""
    rate = await page_rate(session, extraction_mode)
    report = PreflightReport(extraction_mode=extraction_mode, rate=rate)

    for rejected in intake.rejected:
        report.files.append(
            PreflightFile(
                id=f"rejected:{uuid.uuid4().hex[:12]}",
                filename=rejected.filename,
                verdict="rejected",
                byte_size=0,
                source_archive=rejected.source_archive,
                code=rejected.code,
                reason=rejected.reason,
            )
        )

    # Files already claimed by an earlier entry in *this* upload. The same PDF
    # twice in one zip is a duplicate of itself, and only the first copy is work.
    seen: set[str] = set()

    for accepted in intake.accepted:
        report.files.append(
            await _classify(
                session,
                accepted,
                auth_user_id=auth_user_id,
                rate=rate,
                seen=seen,
            )
        )

    log.info(
        "preflight.analysed",
        ready=len(report.ready),
        duplicates=len(report.duplicates),
        rejected=len(report.rejected),
        pages=report.total_pages,
        cost_basis=rate.basis,
    )
    return report


async def _classify(
    session: AsyncSession,
    file: IntakeFile,
    *,
    auth_user_id: str,
    rate: PageRate,
    seen: set[str],
) -> PreflightFile:
    _, sha256 = hash_bytes(file.data)

    row = PreflightFile(
        id=sha256,
        filename=file.filename,
        verdict="ready",
        byte_size=file.byte_size,
        source_archive=file.source_archive,
        sha256=sha256,
        page_count=file.page_count,
    )

    # Staged before the verdict is decided: a duplicate is still a valid PDF, and
    # being able to open it beside the original is how a user confirms it really
    # is the same document.
    await get_storage().put(staging_key(auth_user_id, sha256), file.data)

    if sha256 in seen:
        row.verdict = "duplicate"
        row.code = "duplicate_in_upload"
        row.reason = "The same PDF appears more than once in this upload."
        # A second row for one hash would collide as a React key and as a
        # dictionary key; the suffix keeps it addressable.
        row.id = f"{sha256}:{uuid.uuid4().hex[:8]}"
        return row

    seen.add(sha256)

    existing = (
        await session.execute(select(Document).where(Document.sha256 == sha256))
    ).scalar_one_or_none()

    if existing is not None and existing.status not in REPROCESSABLE:
        row.verdict = "duplicate"
        row.code = "duplicate"
        row.reason = (
            f"This exact PDF was already processed on "
            f"{existing.created_at:%d %b %Y} as {existing.filename!r}."
        )
        row.duplicate_of_document_id = existing.id
        row.duplicate_of_filename = existing.filename
        row.duplicate_processed_at = existing.created_at
        return row

    if existing is not None:
        # An earlier run of this file failed. Re-running it is allowed and is not
        # a duplicate — say so, because "ready" on a file the user knows they
        # uploaded before otherwise looks like the dedupe gate missing one.
        row.code = "retry"
        row.reason = "A previous run of this file did not finish. It will be retried."

    row.estimated_cost_usd = rate.for_pages(file.page_count)
    return row


async def load_staged(auth_user_id: str, sha256: str) -> bytes:
    return await get_storage().get(staging_key(auth_user_id, sha256))


async def discard_staged(auth_user_id: str, hashes: list[str]) -> None:
    """Best-effort cleanup once staged bytes have been ingested.

    Failure here is deliberately swallowed. The batch is already committed, and
    an undeleted staging object is litter that a lifecycle rule will collect —
    turning it into an error would fail an upload that actually succeeded.
    """
    storage = get_storage()
    for sha256 in hashes:
        try:
            await storage.delete(staging_key(auth_user_id, sha256))
        except Exception as exc:  # cleanup failure must never fail a committed batch
            log.warning("preflight.staging_cleanup_failed", sha256=sha256[:12], error=str(exc))

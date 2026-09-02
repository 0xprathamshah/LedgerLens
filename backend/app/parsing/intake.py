"""Upload intake: validation, zip expansion, hardening (PROJECT.md §1 stage 1, §10).

The governing rule from the brief: **one bad file never fails the batch.** Every
rejection is per-file, carries a message a human can act on, and the rest of the
upload proceeds. Rejections are recorded on the batch so the UI can say exactly
what was skipped and why.

Everything a zip archive claims about itself is treated as hostile:

* **zip-bomb** — entry count cap, per-entry and total uncompressed size caps, and
  a compression-ratio cap. The declared size in the central directory is checked
  *before* decompressing, and the actual read is capped too, because that header
  is attacker-controlled and can simply lie.
* **zip-slip** — absolute paths, drive letters and `..` segments are rejected. We
  never write archive entries to disk under their own names anyway, but the check
  stays: defence in depth costs nothing here.
* **nested zips** — refused outright. Recursive expansion is the other half of
  every zip-bomb, and a zip of zips of invoices is not a real workflow.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field

from app.core.config import settings
from app.core.logging import get_logger
from app.parsing import pdf_utils

log = get_logger(__name__)

ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")

# macOS zips carry a parallel __MACOSX/ tree of AppleDouble resource forks. They
# are not user files, and silently skipping them avoids a wall of confusing
# "not a PDF" rejections on every zip produced on a Mac.
_IGNORED_NAMES = ("__MACOSX/", ".DS_Store", "Thumbs.db")


@dataclass(frozen=True, slots=True)
class IntakeFile:
    """A PDF that passed intake and is ready to be stored."""

    filename: str
    data: bytes
    page_count: int
    source_archive: str | None = None

    @property
    def byte_size(self) -> int:
        return len(self.data)


@dataclass(frozen=True, slots=True)
class RejectedFile:
    filename: str
    code: str
    reason: str
    source_archive: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "filename": self.filename,
            "code": self.code,
            "reason": self.reason,
            "source_archive": self.source_archive,
        }


@dataclass(slots=True)
class IntakeResult:
    accepted: list[IntakeFile] = field(default_factory=list)
    rejected: list[RejectedFile] = field(default_factory=list)

    @property
    def total_bytes(self) -> int:
        return sum(f.byte_size for f in self.accepted)

    def merge(self, other: IntakeResult) -> None:
        self.accepted.extend(other.accepted)
        self.rejected.extend(other.rejected)


def is_zip(filename: str, data: bytes) -> bool:
    return data[:4] in ZIP_MAGIC or filename.lower().endswith(".zip")


async def process_upload(filename: str, data: bytes) -> IntakeResult:
    """Validate one uploaded file, expanding it if it is a zip archive."""
    if is_zip(filename, data):
        return await _expand_zip(filename, data)

    result = IntakeResult()
    accepted, rejection = await _accept_pdf(filename, data, source_archive=None)
    if accepted is not None:
        result.accepted.append(accepted)
    if rejection is not None:
        result.rejected.append(rejection)
    return result


async def _accept_pdf(
    filename: str, data: bytes, *, source_archive: str | None
) -> tuple[IntakeFile | None, RejectedFile | None]:
    """Validate a single candidate PDF. Returns exactly one of (accepted, rejected)."""

    def reject(code: str, reason: str) -> tuple[None, RejectedFile]:
        log.info("intake.rejected", filename=filename, code=code)
        return None, RejectedFile(
            filename=filename, code=code, reason=reason, source_archive=source_archive
        )

    if not data:
        return reject("empty_file", "The file is empty.")

    if len(data) > settings.max_file_size_bytes:
        return reject(
            "file_too_large",
            f"File is {len(data) / 1_048_576:.1f} MB; the limit is "
            f"{settings.max_file_size_mb} MB.",
        )

    # Magic bytes, not the extension: a .pdf suffix is a claim, not evidence.
    if not pdf_utils.looks_like_pdf(data):
        return reject(
            "not_a_pdf",
            "Sorry — intake only accepts PDF files. This file is not a PDF.",
        )

    try:
        info = await pdf_utils.inspect(data)
    except Exception as exc:
        return reject("unreadable_pdf", f"The PDF could not be opened: {exc}")

    if info.is_encrypted:
        return reject(
            "encrypted_pdf",
            "This PDF is password-protected. Remove the password and upload it again.",
        )

    if info.page_count < 1:
        return reject("empty_pdf", "The PDF has no pages.")

    return (
        IntakeFile(
            filename=filename,
            data=data,
            page_count=info.page_count,
            source_archive=source_archive,
        ),
        None,
    )


async def _expand_zip(archive_name: str, data: bytes) -> IntakeResult:
    result = IntakeResult()

    if len(data) > settings.max_batch_size_bytes:
        result.rejected.append(
            RejectedFile(
                filename=archive_name,
                code="archive_too_large",
                reason=f"Archive exceeds the {settings.max_batch_size_mb} MB batch limit.",
            )
        )
        return result

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        result.rejected.append(
            RejectedFile(
                filename=archive_name,
                code="bad_archive",
                reason=f"The archive is corrupt and could not be opened: {exc}",
            )
        )
        return result

    with archive:
        entries = [e for e in archive.infolist() if not _is_ignored(e)]

        if len(entries) > settings.max_zip_entries:
            result.rejected.append(
                RejectedFile(
                    filename=archive_name,
                    code="too_many_entries",
                    reason=(
                        f"The archive holds {len(entries)} files; the limit is "
                        f"{settings.max_zip_entries}."
                    ),
                )
            )
            return result

        # Declared uncompressed total, checked before a single byte is inflated.
        declared_total = sum(e.file_size for e in entries)
        if declared_total > settings.max_batch_size_bytes:
            result.rejected.append(
                RejectedFile(
                    filename=archive_name,
                    code="zip_bomb",
                    reason=(
                        f"The archive expands to {declared_total / 1_048_576:.0f} MB, "
                        f"over the {settings.max_batch_size_mb} MB limit."
                    ),
                )
            )
            return result

        budget = settings.max_batch_size_bytes

        for entry in entries:
            name = entry.filename
            rejection = _screen_entry(entry, archive_name)
            if rejection is not None:
                result.rejected.append(rejection)
                continue

            if entry.file_size > budget:
                result.rejected.append(
                    RejectedFile(
                        filename=name,
                        code="batch_size_exceeded",
                        reason="Skipped: the batch size limit was reached before this file.",
                        source_archive=archive_name,
                    )
                )
                continue

            try:
                # Read one byte past the declared size. The central directory is
                # attacker-controlled: an entry can declare 1 KB and inflate to
                # gigabytes, and only the actual read reveals that.
                with archive.open(entry) as handle:
                    payload = handle.read(entry.file_size + 1)
            except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
                result.rejected.append(
                    RejectedFile(
                        filename=name,
                        code="unreadable_entry",
                        reason=f"Could not read this entry from the archive: {exc}",
                        source_archive=archive_name,
                    )
                )
                continue

            if len(payload) > entry.file_size:
                result.rejected.append(
                    RejectedFile(
                        filename=name,
                        code="zip_bomb",
                        reason="Entry inflates beyond its declared size — refused.",
                        source_archive=archive_name,
                    )
                )
                continue

            accepted, rejected = await _accept_pdf(
                _leaf_name(name), payload, source_archive=archive_name
            )
            if accepted is not None:
                result.accepted.append(accepted)
                budget -= accepted.byte_size
            if rejected is not None:
                result.rejected.append(rejected)

    if not result.accepted and not result.rejected:
        result.rejected.append(
            RejectedFile(
                filename=archive_name,
                code="empty_archive",
                reason="The archive contains no files.",
            )
        )

    log.info(
        "intake.archive_expanded",
        archive=archive_name,
        accepted=len(result.accepted),
        rejected=len(result.rejected),
    )
    return result


def _screen_entry(entry: zipfile.ZipInfo, archive_name: str) -> RejectedFile | None:
    """Structural checks on one archive entry, before any decompression."""
    name = entry.filename

    def reject(code: str, reason: str) -> RejectedFile:
        return RejectedFile(
            filename=name, code=code, reason=reason, source_archive=archive_name
        )

    # zip-slip: an entry that tries to escape the extraction root.
    normalised = name.replace("\\", "/")
    if normalised.startswith("/") or ".." in normalised.split("/"):
        return reject("unsafe_path", "Entry path escapes the archive root — refused.")
    if len(name) > 1 and name[1] == ":":
        return reject("unsafe_path", "Entry uses an absolute path — refused.")

    if name.lower().endswith(".zip"):
        return reject(
            "nested_archive",
            "Nested archives are not supported. Upload the PDFs directly.",
        )

    if entry.file_size > settings.max_file_size_bytes:
        return reject(
            "file_too_large",
            f"File is {entry.file_size / 1_048_576:.1f} MB; the limit is "
            f"{settings.max_file_size_mb} MB.",
        )

    # Compression-ratio cap: the classic zip bomb is a tiny entry that inflates
    # enormously. compress_size == 0 happens for stored empty files.
    if entry.compress_size > 0:
        ratio = entry.file_size / entry.compress_size
        if ratio > settings.max_zip_compression_ratio:
            return reject(
                "zip_bomb",
                f"Entry compression ratio {ratio:.0f}:1 exceeds the safety limit.",
            )

    return None


def _is_ignored(entry: zipfile.ZipInfo) -> bool:
    name = entry.filename
    if entry.is_dir():
        return True
    leaf = name.replace("\\", "/").split("/")[-1]
    return name.startswith("__MACOSX/") or leaf in _IGNORED_NAMES


def _leaf_name(path: str) -> str:
    """`invoices/2026/acme.pdf` -> `acme.pdf`. Directory structure inside the
    archive is organisational, not meaningful to the pipeline."""
    return path.replace("\\", "/").rstrip("/").split("/")[-1] or path

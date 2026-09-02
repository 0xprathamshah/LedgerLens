"""Pipeline enumerations.

All of these are persisted as VARCHAR + CHECK constraint (not native PG enums) —
adding a value is then an ordinary migration instead of an `ALTER TYPE` dance.
"""

from __future__ import annotations

from enum import StrEnum


class UserRole(StrEnum):
    ADMIN = "admin"
    APPROVER = "approver"
    VIEWER = "viewer"


class ExtractionMode(StrEnum):
    LLM_VISION = "llm_vision"
    AGENTIC_OCR = "agentic_ocr"


class BatchStatus(StrEnum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    COMPLETED_WITH_ERRORS = "completed_with_errors"
    FAILED = "failed"


class DocumentStatus(StrEnum):
    """Per-PDF lifecycle. Each value is a resumable checkpoint (PROJECT.md §11)."""

    UPLOADED = "uploaded"
    DUPLICATE = "duplicate"
    PARSING = "parsing"
    PARSED = "parsed"
    CLASSIFYING = "classifying"
    SEGMENTING = "segmenting"
    SEGMENTED = "segmented"
    EXTRACTING = "extracting"
    EXTRACTED = "extracted"
    NEEDS_REVIEW = "needs_review"
    COMPLETED = "completed"
    FAILED = "failed"


class InvoiceStatus(StrEnum):
    """Per-logical-invoice lifecycle, mirroring the stage sequence in PROJECT.md §1."""

    EXTRACTED = "extracted"
    VENDOR_MATCHING = "vendor_matching"
    VENDOR_MATCHED = "vendor_matched"
    GL_CODING = "gl_coding"
    GL_CODED = "gl_coded"
    VALIDATING = "validating"
    VALIDATED = "validated"
    NEEDS_REVIEW = "needs_review"
    APPROVED = "approved"
    PUSHING = "pushing"
    PUSHED = "pushed"
    REJECTED = "rejected"
    FAILED = "failed"


class ReviewReason(StrEnum):
    VENDOR_LOW_CONFIDENCE = "vendor_low_confidence"
    VENDOR_AMBIGUOUS = "vendor_ambiguous"
    VENDOR_NOT_FOUND = "vendor_not_found"
    GL_LOW_CONFIDENCE = "gl_low_confidence"
    VALIDATION_FAILED = "validation_failed"
    EXTRACTION_FAILED = "extraction_failed"
    SEGMENTATION_UNCERTAIN = "segmentation_uncertain"
    PAGE_TOO_LARGE = "page_too_large"
    EXTRACTION_TRUNCATED = "extraction_truncated"
    CHUNK_CONFLICT = "chunk_conflict"
    QBO_REJECTED = "qbo_rejected"
    DUPLICATE_INVOICE = "duplicate_invoice"


class ReviewStatus(StrEnum):
    OPEN = "open"
    IN_PROGRESS = "in_progress"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class Severity(StrEnum):
    ERROR = "error"
    WARN = "warn"
    INFO = "info"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


class JobType(StrEnum):
    INGEST_DOCUMENT = "ingest_document"
    PARSE_DOCUMENT = "parse_document"
    CLASSIFY_DOCUMENT = "classify_document"
    SEGMENT_DOCUMENT = "segment_document"
    EXTRACT_INVOICE = "extract_invoice"
    MATCH_VENDOR = "match_vendor"
    CODE_GL = "code_gl"
    VALIDATE_INVOICE = "validate_invoice"
    PUSH_BILL = "push_bill"
    SYNC_QBO_MASTERS = "sync_qbo_masters"


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class LLMPurpose(StrEnum):
    EXTRACTION = "extraction"
    SEGMENTATION = "segmentation"
    CLASSIFICATION = "classification"
    GL_CODING = "gl_coding"
    REPAIR = "repair"


class PushStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    RECONCILED = "reconciled"


class AliasSource(StrEnum):
    HUMAN = "human"
    QBO = "qbo"
    SEED = "seed"

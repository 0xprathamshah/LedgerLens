"""ORM models — the data model from PROJECT.md §12.

Money is `NUMERIC(18, 4)` everywhere and maps to `Decimal` in Python. Never float:
binary floating point cannot represent 0.10, and §8 validation compares totals to
the cent.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import enums
from app.db.base import Base, TimestampMixin, UUIDPrimaryKeyMixin

# VARCHAR-backed enums: cheap to extend via migration.
Money = Numeric(18, 4)


def _enum(python_enum: type, name: str) -> SAEnum:
    """VARCHAR-backed enum that persists the member **value**, not its name.

    `values_callable` is load-bearing. SQLAlchemy's default is to store
    `JobType.PARSE_DOCUMENT.name` — the uppercase `"PARSE_DOCUMENT"` — while
    every other layer speaks the lowercase value: `str(job_type)` on a StrEnum
    yields `"parse_document"`, that is what the API returns, and that is what the
    raw SQL in `workers/queue.py` and `llm/circuit_breaker.py` compares against.
    Storing names silently breaks those comparisons: the queue's `WHERE status =
    'queued'` matches nothing, so jobs are enqueued and never claimed.
    """
    return SAEnum(
        python_enum,
        name=name,
        native_enum=False,
        length=48,
        validate_strings=True,
        values_callable=lambda enum_cls: [member.value for member in enum_cls],
    )


# ══════════════════════════════════════════════════════════════════════════════
# Identity
# ══════════════════════════════════════════════════════════════════════════════
class UserProfile(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Application-side role for a Neon Auth user.

    Neon Auth owns identity (`neon_auth.users_sync`); we only store authorisation.
    Sign-up is disabled, so rows here are created by an admin, never self-service.
    """

    __tablename__ = "app_user_profile"

    auth_user_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(320))
    display_name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[enums.UserRole] = mapped_column(
        _enum(enums.UserRole, "user_role"), default=enums.UserRole.VIEWER
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ══════════════════════════════════════════════════════════════════════════════
# Ingest
# ══════════════════════════════════════════════════════════════════════════════
class Batch(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "batch"

    auth_user_id: Mapped[str] = mapped_column(String(128), index=True)
    source_filename: Mapped[str | None] = mapped_column(String(512))
    extraction_mode: Mapped[enums.ExtractionMode] = mapped_column(
        _enum(enums.ExtractionMode, "extraction_mode"), default=enums.ExtractionMode.LLM_VISION
    )
    status: Mapped[enums.BatchStatus] = mapped_column(
        _enum(enums.BatchStatus, "batch_status"), default=enums.BatchStatus.PENDING, index=True
    )
    document_count: Mapped[int] = mapped_column(Integer, default=0)
    # Files rejected at intake (non-PDF, oversized, encrypted) with the reason —
    # surfaced in the UI so the user knows exactly what was skipped and why.
    rejected_files: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    documents: Mapped[list[Document]] = relationship(back_populates="batch", cascade="all, delete-orphan")


class Document(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One source PDF."""

    __tablename__ = "document"
    __table_args__ = (
        # sha256 is the authoritative dedupe key (PROJECT.md §1 stage 2).
        UniqueConstraint("sha256", name="uq_document_sha256"),
        Index("ix_document_batch_status", "batch_id", "status"),
    )

    batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("batch.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(512))
    md5: Mapped[str] = mapped_column(String(32), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    byte_size: Mapped[int] = mapped_column(Integer)
    page_count: Mapped[int | None] = mapped_column(Integer)
    storage_key: Mapped[str] = mapped_column(String(1024))
    extraction_mode: Mapped[enums.ExtractionMode] = mapped_column(
        _enum(enums.ExtractionMode, "extraction_mode"), default=enums.ExtractionMode.LLM_VISION
    )
    status: Mapped[enums.DocumentStatus] = mapped_column(
        _enum(enums.DocumentStatus, "document_status"),
        default=enums.DocumentStatus.UPLOADED,
        index=True,
    )
    # Set when this upload duplicates an already-processed file.
    duplicate_of_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id", ondelete="SET NULL")
    )
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)

    batch: Mapped[Batch] = relationship(back_populates="documents")
    invoices: Mapped[list[Invoice]] = relationship(
        back_populates="document", cascade="all, delete-orphan"
    )


class ParseCache(Base, TimestampMixin):
    """Permanent LlamaParse result cache keyed by file hash (PROJECT.md §11).

    LlamaParse's own cache is free for 48h; ours is forever, so a re-upload of the
    same PDF never costs credits again.
    """

    __tablename__ = "parse_cache"

    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    tier: Mapped[str] = mapped_column(String(32), primary_key=True)
    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    page_count: Mapped[int] = mapped_column(Integer)
    # {"1": "# markdown...", "2": "..."} — per page, 1-indexed.
    markdown_by_page: Mapped[dict[str, Any]] = mapped_column(JSONB)
    token_count_by_page: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    credits_used: Mapped[int | None] = mapped_column(Integer)


# ══════════════════════════════════════════════════════════════════════════════
# Master data (synced from QuickBooks)
# ══════════════════════════════════════════════════════════════════════════════
class Vendor(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "vendor"
    __table_args__ = (
        UniqueConstraint("realm_id", "qbo_vendor_id", name="uq_vendor_realm_qbo_id"),
        Index("ix_vendor_normalized_name_trgm", "normalized_name",
              postgresql_using="gin", postgresql_ops={"normalized_name": "gin_trgm_ops"}),
    )

    realm_id: Mapped[str] = mapped_column(String(64), index=True)
    qbo_vendor_id: Mapped[str] = mapped_column(String(64))
    display_name: Mapped[str] = mapped_column(String(512))
    normalized_name: Mapped[str] = mapped_column(String(512), index=True)
    default_gl_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("gl_account.id", ondelete="SET NULL")
    )
    currency: Mapped[str | None] = mapped_column(String(3))
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    qbo_sync_token: Mapped[str | None] = mapped_column(String(32))
    qbo_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    aliases: Mapped[list[VendorAlias]] = relationship(
        back_populates="vendor", cascade="all, delete-orphan"
    )


class VendorAlias(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """The learning loop (PROJECT.md §6): every human vendor resolution lands here,
    so the same messy descriptor is an exact hit forever after."""

    __tablename__ = "vendor_alias"
    __table_args__ = (
        UniqueConstraint("realm_id", "alias_normalized", name="uq_vendor_alias_realm_alias"),
    )

    realm_id: Mapped[str] = mapped_column(String(64), index=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendor.id", ondelete="CASCADE"), index=True
    )
    alias_raw: Mapped[str] = mapped_column(String(512))
    alias_normalized: Mapped[str] = mapped_column(String(512), index=True)
    source: Mapped[enums.AliasSource] = mapped_column(
        _enum(enums.AliasSource, "alias_source"), default=enums.AliasSource.HUMAN
    )
    created_by: Mapped[str | None] = mapped_column(String(128))

    vendor: Mapped[Vendor] = relationship(back_populates="aliases")


class VendorBrandGuard(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Curated known-distinct pairs under one brand family (PROJECT.md §6).

    The `AMZN Mktp US` vs `Amazon Web Services` case: these can never auto-match to
    each other regardless of string similarity.
    """

    __tablename__ = "vendor_brand_guard"
    __table_args__ = (UniqueConstraint("realm_id", "pattern_a", "pattern_b", name="uq_brand_guard_pair"),)

    realm_id: Mapped[str] = mapped_column(String(64), index=True)
    brand_family: Mapped[str] = mapped_column(String(128), index=True)
    pattern_a: Mapped[str] = mapped_column(String(256))
    pattern_b: Mapped[str] = mapped_column(String(256))
    note: Mapped[str | None] = mapped_column(Text)


class GLAccount(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "gl_account"
    __table_args__ = (
        UniqueConstraint("realm_id", "qbo_account_id", name="uq_gl_account_realm_qbo_id"),
    )

    realm_id: Mapped[str] = mapped_column(String(64), index=True)
    qbo_account_id: Mapped[str] = mapped_column(String(64))
    acct_num: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(512), index=True)
    fully_qualified_name: Mapped[str | None] = mapped_column(String(1024))
    account_type: Mapped[str | None] = mapped_column(String(128))
    account_sub_type: Mapped[str | None] = mapped_column(String(128))
    classification: Mapped[str | None] = mapped_column(String(64))
    # V010: only postable accounts may be assigned to a bill line.
    is_postable: Mapped[bool] = mapped_column(Boolean, default=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    qbo_sync_token: Mapped[str | None] = mapped_column(String(32))


class VendorCodingHistory(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Feeds the "vendor's last 3 codings" prompt input (PROJECT.md §7)."""

    __tablename__ = "vendor_coding_history"
    __table_args__ = (Index("ix_vendor_coding_history_vendor_coded_at", "vendor_id", "coded_at"),)

    vendor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendor.id", ondelete="CASCADE"), index=True
    )
    gl_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("gl_account.id", ondelete="CASCADE")
    )
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice.id", ondelete="SET NULL")
    )
    coded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    coded_by: Mapped[str | None] = mapped_column(String(128))
    was_human_correction: Mapped[bool] = mapped_column(Boolean, default=False)


# ══════════════════════════════════════════════════════════════════════════════
# Invoices
# ══════════════════════════════════════════════════════════════════════════════
class Invoice(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One *logical* invoice. A single PDF may contain many (PROJECT.md §5.2a)."""

    __tablename__ = "invoice"
    __table_args__ = (
        # V007 hard duplicate block. Partial-unique in the migration so multiple
        # unmatched (vendor_id IS NULL) invoices can coexist.
        Index(
            "uq_invoice_vendor_number",
            "vendor_id",
            "invoice_number",
            unique=True,
            postgresql_where=text("vendor_id IS NOT NULL AND invoice_number IS NOT NULL"),
        ),
        Index("ix_invoice_status_created", "status", "created_at"),
        CheckConstraint("page_start <= page_end", name="page_range_ordered"),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id", ondelete="CASCADE"), index=True
    )
    page_start: Mapped[int] = mapped_column(Integer, default=1)
    page_end: Mapped[int] = mapped_column(Integer, default=1)

    # ── Extracted fields ──
    vendor_raw: Mapped[str | None] = mapped_column(String(512))
    invoice_number: Mapped[str | None] = mapped_column(String(128), index=True)
    invoice_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str | None] = mapped_column(String(3))
    subtotal: Mapped[Decimal | None] = mapped_column(Money)
    tax: Mapped[Decimal | None] = mapped_column(Money)
    shipping: Mapped[Decimal | None] = mapped_column(Money)
    discount: Mapped[Decimal | None] = mapped_column(Money)
    total: Mapped[Decimal | None] = mapped_column(Money)
    po_number: Mapped[str | None] = mapped_column(String(128))
    memo: Mapped[str | None] = mapped_column(Text)

    # ── Resolution ──
    vendor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("vendor.id", ondelete="SET NULL"), index=True
    )
    vendor_match_score: Mapped[float | None] = mapped_column()
    vendor_match_candidates: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    gl_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("gl_account.id", ondelete="SET NULL")
    )
    gl_confidence: Mapped[float | None] = mapped_column()
    gl_reason: Mapped[str | None] = mapped_column(Text)

    # ── Provenance ──
    extraction_mode: Mapped[enums.ExtractionMode] = mapped_column(
        _enum(enums.ExtractionMode, "extraction_mode"), default=enums.ExtractionMode.LLM_VISION
    )
    extraction_model: Mapped[str | None] = mapped_column(String(128))
    chunk_count: Mapped[int] = mapped_column(Integer, default=1)
    raw_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    status: Mapped[enums.InvoiceStatus] = mapped_column(
        _enum(enums.InvoiceStatus, "invoice_status"),
        default=enums.InvoiceStatus.EXTRACTED,
        index=True,
    )
    approved_by: Mapped[str | None] = mapped_column(String(128))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    document: Mapped[Document] = relationship(back_populates="invoices")
    line_items: Mapped[list[InvoiceLineItem]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceLineItem.line_no"
    )
    validation_results: Mapped[list[ValidationResult]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan"
    )


class InvoiceLineItem(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "invoice_line_item"
    __table_args__ = (UniqueConstraint("invoice_id", "line_no", name="uq_line_item_invoice_line_no"),)

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice.id", ondelete="CASCADE"), index=True
    )
    line_no: Mapped[int] = mapped_column(Integer)
    page_no: Mapped[int | None] = mapped_column(Integer)
    description: Mapped[str | None] = mapped_column(Text)
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 6))
    unit_price: Mapped[Decimal | None] = mapped_column(Money)
    amount: Mapped[Decimal | None] = mapped_column(Money)
    gl_account_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("gl_account.id", ondelete="SET NULL")
    )
    gl_confidence: Mapped[float | None] = mapped_column()
    gl_reason: Mapped[str | None] = mapped_column(Text)

    invoice: Mapped[Invoice] = relationship(back_populates="line_items")


# ══════════════════════════════════════════════════════════════════════════════
# Validation & review
# ══════════════════════════════════════════════════════════════════════════════
class ValidationResult(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One rule outcome (PROJECT.md §8). Persisted pass *and* fail so the review UI
    can show exactly which check failed and by how much."""

    __tablename__ = "validation_result"
    __table_args__ = (UniqueConstraint("invoice_id", "rule_code", name="uq_validation_invoice_rule"),)

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice.id", ondelete="CASCADE"), index=True
    )
    rule_code: Mapped[str] = mapped_column(String(16))
    severity: Mapped[enums.Severity] = mapped_column(_enum(enums.Severity, "severity"))
    passed: Mapped[bool] = mapped_column(Boolean, index=True)
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)

    invoice: Mapped[Invoice] = relationship(back_populates="validation_results")


class ReviewTask(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "review_task"
    __table_args__ = (Index("ix_review_task_status_created", "status", "created_at"),)

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice.id", ondelete="CASCADE"), index=True
    )
    reason_code: Mapped[enums.ReviewReason] = mapped_column(
        _enum(enums.ReviewReason, "review_reason"), index=True
    )
    detail: Mapped[str | None] = mapped_column(Text)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    status: Mapped[enums.ReviewStatus] = mapped_column(
        _enum(enums.ReviewStatus, "review_status"), default=enums.ReviewStatus.OPEN
    )
    assigned_to: Mapped[str | None] = mapped_column(String(128))
    resolved_by: Mapped[str | None] = mapped_column(String(128))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


# ══════════════════════════════════════════════════════════════════════════════
# QuickBooks
# ══════════════════════════════════════════════════════════════════════════════
class QBOConnection(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """OAuth tokens, encrypted at rest with AAD bound to the realm (PROJECT.md §9)."""

    __tablename__ = "qbo_connection"
    __table_args__ = (UniqueConstraint("realm_id", name="uq_qbo_connection_realm"),)

    realm_id: Mapped[str] = mapped_column(String(64))
    environment: Mapped[str] = mapped_column(String(16), default="sandbox")
    company_name: Mapped[str | None] = mapped_column(String(512))
    home_currency: Mapped[str | None] = mapped_column(String(3))
    multicurrency_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    access_token_enc: Mapped[str] = mapped_column(Text)
    refresh_token_enc: Mapped[str] = mapped_column(Text)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_masters_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # CDC watermark for incremental Vendor/Account sync.
    cdc_cursor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class QBOPush(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One push attempt. `request_id` is the Intuit idempotency key (PROJECT.md §9)."""

    __tablename__ = "qbo_push"
    __table_args__ = (
        UniqueConstraint("request_id", name="uq_qbo_push_request_id"),
        Index("ix_qbo_push_invoice_status", "invoice_id", "status"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice.id", ondelete="CASCADE"), index=True
    )
    realm_id: Mapped[str] = mapped_column(String(64), index=True)
    request_id: Mapped[str] = mapped_column(String(64))
    doc_number: Mapped[str | None] = mapped_column(String(128))
    qbo_bill_id: Mapped[str | None] = mapped_column(String(64), index=True)
    status: Mapped[enums.PushStatus] = mapped_column(
        _enum(enums.PushStatus, "push_status"), default=enums.PushStatus.PENDING
    )
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    request_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    response_payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    fault_code: Mapped[str | None] = mapped_column(String(32))
    fault_message: Mapped[str | None] = mapped_column(Text)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ══════════════════════════════════════════════════════════════════════════════
# Infrastructure
# ══════════════════════════════════════════════════════════════════════════════
class Job(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Durable queue row. Claimed with `FOR UPDATE SKIP LOCKED` (PROJECT.md §11)."""

    __tablename__ = "job"
    __table_args__ = (
        # The claim query's covering index: status + run_at + priority.
        Index("ix_job_claim", "status", "run_at", "priority"),
        # Idempotency: one live job per (type, dedupe_key).
        Index(
            "uq_job_type_dedupe",
            "job_type",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL AND status IN ('queued', 'running')"),
        ),
    )

    job_type: Mapped[enums.JobType] = mapped_column(_enum(enums.JobType, "job_type"), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    dedupe_key: Mapped[str | None] = mapped_column(String(256))
    status: Mapped[enums.JobStatus] = mapped_column(
        _enum(enums.JobStatus, "job_status"), default=enums.JobStatus.QUEUED
    )
    priority: Mapped[int] = mapped_column(Integer, default=100)  # lower runs first
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    locked_by: Mapped[str | None] = mapped_column(String(128))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Visibility timeout: a crashed worker's job is reclaimable after this instant.
    lock_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CircuitBreakerState(Base, TimestampMixin):
    """Breaker state shared across every worker process (PROJECT.md §4.2).

    Deliberately *not* in-process: a per-worker breaker resets on restart and lets
    N workers each hammer a dead provider N times before tripping.
    """

    __tablename__ = "circuit_state"

    model: Mapped[str] = mapped_column(String(128), primary_key=True)
    state: Mapped[enums.CircuitState] = mapped_column(
        _enum(enums.CircuitState, "circuit_state"), default=enums.CircuitState.CLOSED
    )
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    # Rolling outcome window: [true, false, ...] most-recent-last.
    recent_outcomes: Mapped[list[Any]] = mapped_column(JSONB, default=list)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=30)
    half_open_probe_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)


class LLMCallLog(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Cost dashboard and post-mortem trail. Metadata only — no prompt text."""

    __tablename__ = "llm_call_log"
    __table_args__ = (Index("ix_llm_call_log_model_created", "model", "created_at"),)

    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("invoice.id", ondelete="SET NULL"), index=True
    )
    document_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("document.id", ondelete="SET NULL")
    )
    purpose: Mapped[enums.LLMPurpose] = mapped_column(_enum(enums.LLMPurpose, "llm_purpose"))
    model: Mapped[str] = mapped_column(String(128))
    is_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    chunk_index: Mapped[int | None] = mapped_column(Integer)
    chunk_total: Mapped[int | None] = mapped_column(Integer)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    circuit_state: Mapped[str | None] = mapped_column(String(16))
    success: Mapped[bool] = mapped_column(Boolean, index=True)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)


class AuditLog(Base, UUIDPrimaryKeyMixin):
    """Who changed what, when (PROJECT.md §10). Append-only."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity", "entity_type", "entity_id"),)

    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    actor: Mapped[str] = mapped_column(String(128), index=True)
    action: Mapped[str] = mapped_column(String(64))
    entity_type: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[str] = mapped_column(String(64))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    ip_address: Mapped[str | None] = mapped_column(String(64))


class QBORateBucket(Base, TimestampMixin):
    """Token bucket for the per-realm QuickBooks rate limit (PROJECT.md §9).

    Lives in Postgres rather than in process memory because the limit is imposed
    by Intuit **per realm**, not per worker. Four worker processes each holding a
    private 500/min bucket would send 2000/min and get throttled — the same
    reason `circuit_state` is shared.

    Refill is computed from `updated_at` inside a single atomic UPDATE, so there
    is no background timer to run and no state to lose on restart.
    """

    __tablename__ = "qbo_rate_bucket"

    realm_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tokens: Mapped[float] = mapped_column(Float, default=0.0)
    capacity: Mapped[int] = mapped_column(Integer, default=450)
    refill_per_second: Mapped[float] = mapped_column(Float, default=7.5)

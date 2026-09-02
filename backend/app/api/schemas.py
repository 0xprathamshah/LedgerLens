"""API request/response contracts.

Separate from `app.llm.schemas` (which constrains what models emit) and from the
ORM. Keeping a distinct layer here means the wire format is a deliberate choice
rather than whatever the database happens to look like — a column rename does not
silently become a breaking API change.

Money crosses the wire as a **string**, always. JSON numbers are IEEE doubles in
every browser, so `1035.05` would arrive in JavaScript as a float and any
arithmetic the UI does on it inherits the representation error this system spends
so much effort avoiding. The frontend formats these strings; it never sums them.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer


class ApiModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


def _money(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


# ══════════════════════════════════════════════════════════════════════════════
# Ingest
# ══════════════════════════════════════════════════════════════════════════════
class RejectedFileOut(ApiModel):
    filename: str
    code: str
    reason: str
    source_archive: str | None = None


class IngestedDocumentOut(ApiModel):
    document_id: uuid.UUID
    filename: str
    page_count: int
    is_duplicate: bool = False
    duplicate_of_id: uuid.UUID | None = None
    message: str = ""


class PreflightFileOut(ApiModel):
    """One row in the upload review modal."""

    id: str
    filename: str
    verdict: Literal["ready", "duplicate", "rejected"]
    byte_size: int
    source_archive: str | None = None
    # Present only for a staged PDF — a rejected file has no content we kept.
    sha256: str | None = None
    page_count: int | None = None
    estimated_cost_usd: str | None = None
    code: str | None = None
    reason: str | None = None
    duplicate_of_document_id: uuid.UUID | None = None
    duplicate_of_filename: str | None = None
    duplicate_processed_at: datetime | None = None
    previewable: bool = False


class PreflightTotalsOut(ApiModel):
    files: int
    ready: int
    duplicates: int
    rejected: int
    pages: int
    bytes: int
    estimated_cost_usd: str


class CostBasisOut(ApiModel):
    """Where the estimate came from, so the UI never implies more precision
    than it has (`pipeline/cost_estimate.py`)."""

    basis: Literal["measured", "default"]
    usd_per_page: str
    sample_documents: int
    sample_pages: int
    note: str | None = None


class PreflightResponse(ApiModel):
    extraction_mode: str
    files: list[PreflightFileOut] = Field(default_factory=list)
    totals: PreflightTotalsOut
    cost_basis: CostBasisOut
    can_proceed: bool = False
    staged_sha256: list[str] = Field(default_factory=list)


class UploadResponse(ApiModel):
    batch_id: uuid.UUID
    queued: int
    duplicates: int
    rejected: int
    documents: list[IngestedDocumentOut] = Field(default_factory=list)
    rejected_files: list[RejectedFileOut] = Field(default_factory=list)


# ══════════════════════════════════════════════════════════════════════════════
# Batches and documents
# ══════════════════════════════════════════════════════════════════════════════
class DocumentOut(ApiModel):
    id: uuid.UUID
    batch_id: uuid.UUID
    filename: str
    page_count: int | None
    byte_size: int
    status: str
    extraction_mode: str
    error_code: str | None = None
    error_message: str | None = None
    duplicate_of_id: uuid.UUID | None = None
    invoice_count: int = 0
    created_at: datetime


class BatchOut(ApiModel):
    id: uuid.UUID
    source_filename: str | None
    status: str
    extraction_mode: str
    document_count: int
    created_at: datetime
    completed_at: datetime | None = None
    rejected_files: list[dict[str, Any]] = Field(default_factory=list)
    counts_by_status: dict[str, int] = Field(default_factory=dict)


class BatchDetailOut(BatchOut):
    documents: list[DocumentOut] = Field(default_factory=list)


class DocumentProgressOut(ApiModel):
    """One document's position in the pipeline, for the live progress modal."""

    id: uuid.UUID
    filename: str
    status: str
    page_count: int | None = None
    invoice_count: int = 0
    error_message: str | None = None


class BatchProgressOut(ApiModel):
    """Payload streamed over SSE while a batch processes."""

    batch_id: uuid.UUID
    status: str
    document_count: int
    counts_by_status: dict[str, int] = Field(default_factory=dict)
    invoices_total: int = 0
    invoices_pushed: int = 0
    invoices_needing_review: int = 0
    is_complete: bool = False
    # Per-document rows so the modal can name the step each file is on rather
    # than showing one undifferentiated bar. Capped — a 500-PDF batch must not
    # push half a megabyte of JSON every two seconds.
    documents: list[DocumentProgressOut] = Field(default_factory=list)
    documents_truncated: bool = False
    elapsed_seconds: float = 0.0


# ══════════════════════════════════════════════════════════════════════════════
# Invoices
# ══════════════════════════════════════════════════════════════════════════════
class LineItemOut(ApiModel):
    id: uuid.UUID
    line_no: int
    page_no: int | None
    description: str | None
    quantity: Decimal | None
    unit_price: Decimal | None
    amount: Decimal | None
    gl_account_id: uuid.UUID | None = None
    gl_confidence: float | None = None
    gl_reason: str | None = None

    @field_serializer("quantity", "unit_price", "amount")
    def _serialise_money(self, value: Decimal | None) -> str | None:
        return _money(value)


class ValidationResultOut(ApiModel):
    rule_code: str
    severity: str
    passed: bool
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class VendorRefOut(ApiModel):
    id: uuid.UUID
    display_name: str
    qbo_vendor_id: str
    currency: str | None = None


class AccountRefOut(ApiModel):
    id: uuid.UUID
    name: str
    qbo_account_id: str
    acct_num: str | None = None
    account_type: str | None = None


class InvoiceOut(ApiModel):
    id: uuid.UUID
    document_id: uuid.UUID
    page_start: int
    page_end: int
    status: str

    vendor_raw: str | None
    invoice_number: str | None
    invoice_date: date | None
    due_date: date | None
    currency: str | None
    subtotal: Decimal | None
    tax: Decimal | None
    shipping: Decimal | None
    discount: Decimal | None
    total: Decimal | None
    po_number: str | None = None
    memo: str | None = None

    vendor_id: uuid.UUID | None = None
    vendor_match_score: float | None = None
    gl_account_id: uuid.UUID | None = None
    gl_confidence: float | None = None
    gl_reason: str | None = None

    extraction_model: str | None = None
    chunk_count: int = 1
    created_at: datetime

    @field_serializer("subtotal", "tax", "shipping", "discount", "total")
    def _serialise_money(self, value: Decimal | None) -> str | None:
        return _money(value)


class InvoiceDetailOut(InvoiceOut):
    filename: str | None = None
    line_items: list[LineItemOut] = Field(default_factory=list)
    validation_results: list[ValidationResultOut] = Field(default_factory=list)
    vendor: VendorRefOut | None = None
    gl_account: AccountRefOut | None = None
    vendor_candidates: list[dict[str, Any]] = Field(default_factory=list)
    qbo_bill_id: str | None = None
    open_review_reasons: list[str] = Field(default_factory=list)
    # The invoice this one duplicates, when the pipeline stopped it as a content
    # duplicate (V007). Lets the review screen link straight to the original
    # instead of leaving the reviewer to search for it.
    duplicate_of_invoice_id: uuid.UUID | None = None


class LineItemPatch(BaseModel):
    """One edited line. `id` absent means a newly added line."""

    id: uuid.UUID | None = None
    line_no: int
    page_no: int | None = None
    description: str | None = None
    quantity: Decimal | None = None
    unit_price: Decimal | None = None
    amount: Decimal | None = None
    gl_account_id: uuid.UUID | None = None


class InvoicePatch(BaseModel):
    """Reviewer edits. Every field optional — only what was changed is sent."""

    invoice_number: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = None
    subtotal: Decimal | None = None
    tax: Decimal | None = None
    shipping: Decimal | None = None
    discount: Decimal | None = None
    total: Decimal | None = None
    memo: str | None = None
    vendor_id: uuid.UUID | None = None
    gl_account_id: uuid.UUID | None = None
    line_items: list[LineItemPatch] | None = None
    # Writes a vendor_alias so this descriptor is an exact hit next time (§6).
    learn_vendor_alias: bool = True


class RejectRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=1000)


# ══════════════════════════════════════════════════════════════════════════════
# Review queue
# ══════════════════════════════════════════════════════════════════════════════
class ReviewTaskOut(ApiModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    reason_code: str
    detail: str | None
    status: str
    context: dict[str, Any] = Field(default_factory=dict)
    assigned_to: str | None = None
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime

    # Denormalised so the queue list needs no extra round trip per row.
    vendor_raw: str | None = None
    invoice_number: str | None = None
    invoice_total: Decimal | None = None
    invoice_currency: str | None = None
    filename: str | None = None

    @field_serializer("invoice_total")
    def _serialise_money(self, value: Decimal | None) -> str | None:
        return _money(value)


class ResolveReviewRequest(BaseModel):
    action: str = Field(description="approve | reject | dismiss")
    note: str | None = Field(default=None, max_length=1000)


# ══════════════════════════════════════════════════════════════════════════════
# Masters
# ══════════════════════════════════════════════════════════════════════════════
class VendorOut(ApiModel):
    id: uuid.UUID
    qbo_vendor_id: str
    display_name: str
    normalized_name: str
    currency: str | None
    active: bool
    default_gl_account_id: uuid.UUID | None = None
    alias_count: int = 0


class GLAccountOut(ApiModel):
    id: uuid.UUID
    qbo_account_id: str
    acct_num: str | None
    name: str
    fully_qualified_name: str | None
    account_type: str | None
    classification: str | None
    active: bool
    is_postable: bool


# ══════════════════════════════════════════════════════════════════════════════
# QuickBooks
# ══════════════════════════════════════════════════════════════════════════════
class QBOStatusOut(ApiModel):
    connected: bool
    realm_id: str | None = None
    company_name: str | None = None
    environment: str | None = None
    home_currency: str | None = None
    multicurrency_enabled: bool = False
    last_masters_sync_at: datetime | None = None
    access_expires_at: datetime | None = None
    vendor_count: int = 0
    account_count: int = 0


class QBOConnectOut(ApiModel):
    authorize_url: str
    state: str


# ══════════════════════════════════════════════════════════════════════════════
# Admin / observability
# ══════════════════════════════════════════════════════════════════════════════
class UserProfileOut(ApiModel):
    id: uuid.UUID
    auth_user_id: str
    email: str | None
    display_name: str | None
    role: str
    is_active: bool
    last_seen_at: datetime | None = None
    created_at: datetime


class UserProfileCreate(BaseModel):
    auth_user_id: str = Field(min_length=1, max_length=128)
    email: str | None = Field(default=None, max_length=320)
    display_name: str | None = Field(default=None, max_length=200)
    role: str = "viewer"


class UserProfilePatch(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    display_name: str | None = None


class CostSummaryOut(ApiModel):
    """The cost-per-invoice figure from PROJECT.md §11."""

    window_days: int
    invoices_processed: int
    llm_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_cost_usd: str
    cost_per_invoice_usd: str
    by_model: list[dict[str, Any]] = Field(default_factory=list)
    by_purpose: list[dict[str, Any]] = Field(default_factory=list)


class QueueDepthOut(ApiModel):
    by_status: dict[str, int] = Field(default_factory=dict)
    by_type: dict[str, int] = Field(default_factory=dict)
    oldest_queued_seconds: float | None = None

"""Application error taxonomy.

The distinction that matters most: `RetryableError` vs `PermanentError`. The job
runner retries the former with backoff and dead-letters the latter immediately —
retrying a 400 forever is how queues die.
"""

from __future__ import annotations

from typing import Any


class LedgerLensError(Exception):
    """Base class. `code` is stable and safe to show a user."""

    code = "internal_error"
    http_status = 500

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


# ── Client-facing ─────────────────────────────────────────────────────────────
class ValidationError(LedgerLensError):
    code = "validation_error"
    http_status = 422


class NotFoundError(LedgerLensError):
    code = "not_found"
    http_status = 404


class ConflictError(LedgerLensError):
    code = "conflict"
    http_status = 409


class DuplicateDocumentError(ConflictError):
    code = "duplicate_document"


class AuthenticationError(LedgerLensError):
    code = "unauthenticated"
    http_status = 401


class AuthorizationError(LedgerLensError):
    code = "forbidden"
    http_status = 403


class UnsupportedFileError(ValidationError):
    code = "unsupported_file"
    http_status = 415


# ── Pipeline / worker control flow ────────────────────────────────────────────
class RetryableError(LedgerLensError):
    """Transient. The runner re-queues with backoff."""

    code = "retryable"

    def __init__(
        self, message: str, *, retry_after: float | None = None, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message, details=details)
        self.retry_after = retry_after


class PermanentError(LedgerLensError):
    """Will never succeed on retry. Dead-letter it."""

    code = "permanent"


class NeedsReviewError(LedgerLensError):
    """Not a failure — the pipeline is deliberately handing this to a human."""

    code = "needs_review"

    def __init__(
        self, message: str, *, reason_code: str, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message, details=details)
        self.reason_code = reason_code


# ── External services ─────────────────────────────────────────────────────────
class CircuitOpenError(RetryableError):
    """Every model in the fallback chain has an open breaker (PROJECT.md §4.2)."""

    code = "circuit_open"


class LLMError(LedgerLensError):
    code = "llm_error"


class SchemaViolationError(LLMError):
    """Model returned JSON that does not satisfy the strict schema."""

    code = "llm_schema_violation"


class OutputTruncatedError(LLMError):
    """The model hit `max_tokens` and the JSON stopped mid-value.

    Deliberately distinct from `SchemaViolationError`. The output is malformed,
    but the model did nothing wrong and the provider is healthy — we simply asked
    for more line items than the output budget could hold. Repairing is pointless
    (the repair reply faces the same ceiling) and it must never count against the
    circuit breaker. The fix is to send fewer pages per call, not to retry.
    """

    code = "llm_output_truncated"


class ParseError(LedgerLensError):
    code = "parse_error"


class QuickBooksError(LedgerLensError):
    code = "quickbooks_error"


class QuickBooksBusinessFault(PermanentError):
    """Intuit 6xxx fault — a data problem, not a transport problem. Never retry."""

    code = "quickbooks_business_fault"

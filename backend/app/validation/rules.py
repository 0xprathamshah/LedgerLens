"""Deterministic validation (PROJECT.md §8).

**Zero AI in this module.** This is where real systems live or die. An LLM that
"checks" arithmetic is an LLM that occasionally agrees with a wrong total, and a
wrong total that reaches QuickBooks is a payment that reconciles against nothing.
Every rule here is ordinary Python comparing `Decimal` values.

Money is `Decimal` throughout — never float. `0.1 + 0.2 != 0.3` in binary
floating point, and these rules compare totals to the cent.

Tolerance is `max(±0.02, ±0.5%)`, so a rounding difference on a small invoice and
a rounding difference on a large one are both forgiven proportionally.

Severity decides what happens next:

* **ERROR** blocks the push and opens a review task.
* **WARN** still pushes, but the invoice is flagged in the UI.

Every outcome is persisted — passes included — so the review UI can show exactly
which check failed and by how much, rather than a bare "validation failed".

The rules split into two groups by design. `evaluate()` is a **pure function**
over a pre-loaded `ValidationContext`: no I/O, no session, trivially testable
with hand-built inputs. `validate()` is the thin shell that loads the context
from the database and persists the results.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from statistics import median, pstdev

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.enums import Severity
from app.db.models import (
    Document,
    GLAccount,
    Invoice,
    InvoiceLineItem,
    QBOConnection,
    ValidationResult,
    Vendor,
)
from app.validation import currencies

log = get_logger(__name__)

ZERO = Decimal("0")

# V011: an invoice this far above the vendor's norm is worth a second look.
HISTORY_MEDIAN_MULTIPLE = Decimal("5")
HISTORY_SIGMA_MULTIPLE = Decimal("3")
HISTORY_MIN_SAMPLES = 4

# Text that marks a document as a credit note, where negatives are expected.
_CREDIT_MEMO_MARKERS = ("credit memo", "credit note", "credit invoice", "refund")


@dataclass(frozen=True, slots=True)
class RuleOutcome:
    code: str
    severity: Severity
    passed: bool
    message: str
    details: dict[str, object] = field(default_factory=dict)

    @property
    def blocking(self) -> bool:
        return not self.passed and self.severity is Severity.ERROR


@dataclass(slots=True)
class ValidationContext:
    """Everything the rules need, loaded once.

    Passing a fully-populated context in keeps `evaluate()` pure — the rules
    cannot accidentally issue a query mid-loop, and a test can construct any
    scenario without a database.
    """

    invoice: Invoice
    line_items: list[InvoiceLineItem]
    vendor: Vendor | None = None
    gl_account: GLAccount | None = None
    home_currency: str | None = None
    multicurrency_enabled: bool = False
    duplicate_invoice_id: uuid.UUID | None = None
    duplicate_document_id: uuid.UUID | None = None
    vendor_totals: list[Decimal] = field(default_factory=list)
    today: date = field(default_factory=lambda: datetime.now(UTC).date())

    @property
    def is_credit_memo(self) -> bool:
        haystack = " ".join(
            filter(None, [self.invoice.memo, self.invoice.invoice_number])
        ).lower()
        if any(marker in haystack for marker in _CREDIT_MEMO_MARKERS):
            return True
        # A negative grand total is itself a credit note, whatever it is titled.
        return self.invoice.total is not None and self.invoice.total < ZERO


@dataclass(slots=True)
class ValidationReport:
    outcomes: list[RuleOutcome] = field(default_factory=list)

    @property
    def errors(self) -> list[RuleOutcome]:
        return [o for o in self.outcomes if o.blocking]

    @property
    def warnings(self) -> list[RuleOutcome]:
        return [o for o in self.outcomes if not o.passed and o.severity is Severity.WARN]

    @property
    def passed(self) -> bool:
        """True when nothing blocking failed. Warnings do not block the push."""
        return not self.errors

    def summary(self) -> str:
        if self.passed and not self.warnings:
            return f"All {len(self.outcomes)} checks passed."
        parts = []
        if self.errors:
            parts.append(f"{len(self.errors)} error(s): " + ", ".join(o.code for o in self.errors))
        if self.warnings:
            parts.append(
                f"{len(self.warnings)} warning(s): " + ", ".join(o.code for o in self.warnings)
            )
        return " · ".join(parts)


# ══════════════════════════════════════════════════════════════════════════════
# Tolerance
# ══════════════════════════════════════════════════════════════════════════════
def tolerance_for(reference: Decimal) -> Decimal:
    """`max(±0.02, ±0.5%)` — whichever is larger (PROJECT.md §8).

    A flat 2-cent tolerance is right for a $40 invoice and absurdly tight for a
    $2M one, where per-line rounding legitimately accumulates.
    """
    percentage = abs(reference) * settings.validation_pct_tolerance
    return max(settings.validation_abs_tolerance, percentage)


def within_tolerance(actual: Decimal, expected: Decimal) -> bool:
    return abs(actual - expected) <= tolerance_for(expected)


def _sum_amounts(items: list[InvoiceLineItem]) -> Decimal:
    return sum((i.amount for i in items if i.amount is not None), start=ZERO)


# ══════════════════════════════════════════════════════════════════════════════
# The rules
# ══════════════════════════════════════════════════════════════════════════════
def evaluate(ctx: ValidationContext) -> ValidationReport:
    """Run every rule. Pure — no I/O, fully deterministic."""
    report = ValidationReport()
    for rule in (
        _v001_line_items_sum_to_subtotal,
        _v002_totals_add_up,
        _v003_required_fields,
        _v004_invoice_date_sane,
        _v005_due_after_invoice_date,
        _v006_currency,
        _v007_duplicate_invoice_number,
        _v008_duplicate_file_hash,
        _v009_amounts_positive,
        _v010_gl_account_postable,
        _v011_total_vs_history,
        _v012_line_arithmetic,
    ):
        report.outcomes.append(rule(ctx))
    return report


def _v001_line_items_sum_to_subtotal(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V001", Severity.ERROR

    if not ctx.line_items:
        return RuleOutcome(code, severity, True, "No line items to reconcile.")
    if invoice.subtotal is None:
        # Fall back to the total when no subtotal is printed — many small
        # invoices omit it. Only meaningful when there is no tax or shipping to
        # account for the difference.
        if invoice.total is not None and not invoice.tax and not invoice.shipping:
            expected = invoice.total
            label = "total"
        else:
            return RuleOutcome(
                code, severity, True, "No subtotal printed; nothing to reconcile against."
            )
    else:
        expected = invoice.subtotal
        label = "subtotal"

    actual = _sum_amounts(ctx.line_items)
    if within_tolerance(actual, expected):
        return RuleOutcome(
            code, severity, True, f"Line items sum to the {label} ({actual})."
        )

    difference = actual - expected
    return RuleOutcome(
        code,
        severity,
        False,
        f"Line items sum to {actual} but the {label} is {expected} "
        f"(off by {difference:+}).",
        {
            "line_item_sum": str(actual),
            "expected": str(expected),
            "difference": str(difference),
            "tolerance": str(tolerance_for(expected)),
            "line_count": len(ctx.line_items),
        },
    )


def _v002_totals_add_up(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V002", Severity.ERROR

    if invoice.total is None:
        return RuleOutcome(code, severity, True, "No total printed; nothing to check.")

    subtotal = invoice.subtotal
    if subtotal is None:
        if not ctx.line_items:
            return RuleOutcome(code, severity, True, "No subtotal or line items to check.")
        subtotal = _sum_amounts(ctx.line_items)

    expected = (
        subtotal
        + (invoice.tax or ZERO)
        + (invoice.shipping or ZERO)
        - (invoice.discount or ZERO)
    )

    if within_tolerance(invoice.total, expected):
        return RuleOutcome(code, severity, True, f"Subtotal + tax + shipping − discount = {invoice.total}.")

    return RuleOutcome(
        code,
        severity,
        False,
        f"subtotal {subtotal} + tax {invoice.tax or 0} + shipping "
        f"{invoice.shipping or 0} − discount {invoice.discount or 0} = {expected}, "
        f"but the invoice total is {invoice.total} (off by {invoice.total - expected:+}).",
        {
            "computed": str(expected),
            "stated_total": str(invoice.total),
            "difference": str(invoice.total - expected),
            "tolerance": str(tolerance_for(expected)),
        },
    )


def _v003_required_fields(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V003", Severity.ERROR

    missing = [
        name
        for name, value in (
            ("vendor", invoice.vendor_raw or invoice.vendor_id),
            ("invoice_number", invoice.invoice_number),
            ("invoice_date", invoice.invoice_date),
            ("total", invoice.total),
            ("currency", invoice.currency),
        )
        if value in (None, "")
    ]

    if not missing:
        return RuleOutcome(code, severity, True, "All required fields are present.")
    return RuleOutcome(
        code,
        severity,
        False,
        "Missing required field(s): " + ", ".join(missing) + ".",
        {"missing": missing},
    )


def _v004_invoice_date_sane(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V004", Severity.ERROR

    if invoice.invoice_date is None:
        return RuleOutcome(code, severity, False, "The invoice date could not be read.")

    # One day of slack absorbs timezone differences between the vendor's clock
    # and ours; anything beyond that is a misread date or a forward-dated bill.
    limit = ctx.today + timedelta(days=1)
    if invoice.invoice_date > limit:
        return RuleOutcome(
            code,
            severity,
            False,
            f"Invoice date {invoice.invoice_date.isoformat()} is in the future.",
            {"invoice_date": invoice.invoice_date.isoformat(), "today": ctx.today.isoformat()},
        )
    return RuleOutcome(
        code, severity, True, f"Invoice date {invoice.invoice_date.isoformat()} is plausible."
    )


def _v005_due_after_invoice_date(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V005", Severity.WARN

    if invoice.due_date is None or invoice.invoice_date is None:
        return RuleOutcome(code, severity, True, "No due date to compare.")
    if invoice.due_date >= invoice.invoice_date:
        return RuleOutcome(code, severity, True, "Due date is on or after the invoice date.")

    return RuleOutcome(
        code,
        severity,
        False,
        f"Due date {invoice.due_date.isoformat()} precedes the invoice date "
        f"{invoice.invoice_date.isoformat()}.",
        {
            "due_date": invoice.due_date.isoformat(),
            "invoice_date": invoice.invoice_date.isoformat(),
        },
    )


def _v006_currency(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V006", Severity.ERROR

    if not invoice.currency:
        return RuleOutcome(code, severity, False, "No currency was extracted.")

    currency = invoice.currency.upper()
    if not currencies.is_valid(currency):
        return RuleOutcome(
            code, severity, False, f"{currency!r} is not a valid ISO-4217 currency code.",
            {"currency": currency},
        )

    # Vendor currency wins over home currency: in a multi-currency company a
    # vendor is pinned to one currency and QuickBooks rejects anything else.
    expected = (ctx.vendor.currency if ctx.vendor else None) or ctx.home_currency
    if expected and currency != expected.upper():
        if ctx.multicurrency_enabled and not (ctx.vendor and ctx.vendor.currency):
            return RuleOutcome(
                code, severity, True,
                f"{currency} differs from the home currency {expected.upper()}, "
                "but multi-currency is enabled.",
                {"currency": currency, "home_currency": expected.upper()},
            )
        return RuleOutcome(
            code,
            severity,
            False,
            f"Invoice is in {currency} but the QuickBooks vendor/company expects "
            f"{expected.upper()}.",
            {"currency": currency, "expected": expected.upper()},
        )

    return RuleOutcome(code, severity, True, f"Currency {currency} is valid and consistent.")


def _v007_duplicate_invoice_number(ctx: ValidationContext) -> RuleOutcome:
    code, severity = "V007", Severity.ERROR

    if ctx.duplicate_invoice_id is None:
        return RuleOutcome(
            code, severity, True, "No existing invoice with this number from this vendor."
        )
    return RuleOutcome(
        code,
        severity,
        False,
        f"Invoice {ctx.invoice.invoice_number!r} from this vendor already exists in "
        "LedgerLens. Paying it again would double-pay the vendor.",
        {"existing_invoice_id": str(ctx.duplicate_invoice_id)},
    )


def _v008_duplicate_file_hash(ctx: ValidationContext) -> RuleOutcome:
    code, severity = "V008", Severity.ERROR

    if ctx.duplicate_document_id is None:
        return RuleOutcome(code, severity, True, "This source file has not been processed before.")
    return RuleOutcome(
        code,
        severity,
        False,
        "This exact PDF has already been processed.",
        {"existing_document_id": str(ctx.duplicate_document_id)},
    )


def _v009_amounts_positive(ctx: ValidationContext) -> RuleOutcome:
    invoice = ctx.invoice
    code, severity = "V009", Severity.ERROR

    if invoice.total is None:
        return RuleOutcome(code, severity, True, "No total to check.")

    if ctx.is_credit_memo:
        # Negatives are the whole point of a credit note. Recorded as a pass so
        # the reviewer can see the rule ran and why it was satisfied.
        return RuleOutcome(
            code, severity, True, "Credit memo — negative amounts are expected.",
            {"credit_memo": True},
        )

    if invoice.total <= ZERO:
        return RuleOutcome(
            code, severity, False,
            f"Invoice total is {invoice.total}, which is not a payable amount.",
            {"total": str(invoice.total)},
        )

    negative = [
        {"line_no": i.line_no, "amount": str(i.amount), "description": (i.description or "")[:80]}
        for i in ctx.line_items
        if i.amount is not None and i.amount < ZERO
    ]
    if negative:
        return RuleOutcome(
            code, severity, False,
            f"{len(negative)} line item(s) have negative amounts on a non-credit invoice.",
            {"negative_lines": negative[:10]},
        )

    return RuleOutcome(code, severity, True, "Total and all line amounts are positive.")


def _v010_gl_account_postable(ctx: ValidationContext) -> RuleOutcome:
    code, severity = "V010", Severity.ERROR

    if ctx.invoice.gl_account_id is None:
        return RuleOutcome(code, severity, False, "No GL account has been assigned.")
    if ctx.gl_account is None:
        return RuleOutcome(
            code, severity, False,
            "The assigned GL account no longer exists.",
            {"gl_account_id": str(ctx.invoice.gl_account_id)},
        )
    if not ctx.gl_account.active:
        return RuleOutcome(
            code, severity, False,
            f"GL account {ctx.gl_account.name!r} is inactive in QuickBooks.",
            {"account": ctx.gl_account.name},
        )
    if not ctx.gl_account.is_postable:
        return RuleOutcome(
            code, severity, False,
            f"GL account {ctx.gl_account.name!r} cannot receive a bill line.",
            {"account": ctx.gl_account.name},
        )
    return RuleOutcome(
        code, severity, True, f"GL account {ctx.gl_account.name!r} is active and postable."
    )


def _v011_total_vs_history(ctx: ValidationContext) -> RuleOutcome:
    code, severity = "V011", Severity.WARN
    invoice = ctx.invoice

    if invoice.total is None or len(ctx.vendor_totals) < HISTORY_MIN_SAMPLES:
        return RuleOutcome(
            code, severity, True,
            f"Not enough history for this vendor yet ({len(ctx.vendor_totals)} invoice(s)).",
        )

    totals = [abs(t) for t in ctx.vendor_totals]
    mid = Decimal(str(median(totals)))
    amount = abs(invoice.total)

    if mid > ZERO and amount > mid * HISTORY_MEDIAN_MULTIPLE:
        return RuleOutcome(
            code, severity, False,
            f"Total {invoice.total} is more than {HISTORY_MEDIAN_MULTIPLE}× this vendor's "
            f"median invoice ({mid}).",
            {"total": str(invoice.total), "median": str(mid), "sample_size": len(totals)},
        )

    if len(totals) >= HISTORY_MIN_SAMPLES:
        sigma = Decimal(str(pstdev([float(t) for t in totals])))
        if sigma > ZERO and abs(amount - mid) > sigma * HISTORY_SIGMA_MULTIPLE:
            return RuleOutcome(
                code, severity, False,
                f"Total {invoice.total} is more than {HISTORY_SIGMA_MULTIPLE}σ from this "
                f"vendor's usual amount (median {mid}, σ {sigma:.2f}).",
                {
                    "total": str(invoice.total),
                    "median": str(mid),
                    "sigma": f"{sigma:.2f}",
                    "sample_size": len(totals),
                },
            )

    return RuleOutcome(
        code, severity, True,
        f"Total {invoice.total} is in line with this vendor's history (median {mid}).",
    )


def _v012_line_arithmetic(ctx: ValidationContext) -> RuleOutcome:
    code, severity = "V012", Severity.WARN

    mismatches = []
    for item in ctx.line_items:
        if item.quantity is None or item.unit_price is None or item.amount is None:
            continue
        expected = item.quantity * item.unit_price
        if not within_tolerance(item.amount, expected):
            mismatches.append(
                {
                    "line_no": item.line_no,
                    "description": (item.description or "")[:80],
                    "quantity": str(item.quantity),
                    "unit_price": str(item.unit_price),
                    "amount": str(item.amount),
                    "expected": str(expected),
                }
            )

    if not mismatches:
        return RuleOutcome(code, severity, True, "Every line's qty × unit price matches its amount.")
    return RuleOutcome(
        code,
        severity,
        False,
        f"{len(mismatches)} line(s) where quantity × unit price does not equal the amount.",
        {"mismatches": mismatches[:10]},
    )


# ══════════════════════════════════════════════════════════════════════════════
# Database shell
# ══════════════════════════════════════════════════════════════════════════════
async def build_context(
    session: AsyncSession, invoice: Invoice, *, realm_id: str | None = None
) -> ValidationContext:
    """Load everything the rules need in one pass."""
    line_items = list(
        (
            await session.execute(
                select(InvoiceLineItem)
                .where(InvoiceLineItem.invoice_id == invoice.id)
                .order_by(InvoiceLineItem.line_no)
            )
        ).scalars()
    )

    vendor = (
        await session.get(Vendor, invoice.vendor_id) if invoice.vendor_id else None
    )
    gl_account = (
        await session.get(GLAccount, invoice.gl_account_id) if invoice.gl_account_id else None
    )

    connection = None
    if realm_id:
        connection = (
            await session.execute(
                select(QBOConnection).where(QBOConnection.realm_id == realm_id)
            )
        ).scalar_one_or_none()

    # V007: same vendor, same invoice number, a different invoice row.
    duplicate_invoice_id = None
    if invoice.vendor_id and invoice.invoice_number:
        duplicate_invoice_id = (
            await session.execute(
                select(Invoice.id).where(
                    Invoice.vendor_id == invoice.vendor_id,
                    Invoice.invoice_number == invoice.invoice_number,
                    Invoice.id != invoice.id,
                    Invoice.status.not_in(["rejected", "failed"]),
                )
            )
        ).scalars().first()
    elif invoice.invoice_number:
        # A duplicate the pipeline stopped never got a vendor — `match_vendor`
        # halts before assigning one. Without this branch V007 would pass
        # vacuously on exactly the invoices it was written for, and the rule
        # table would show a clean bill of health next to a "duplicate invoice"
        # review task.
        from app.pipeline import duplicates

        original = await duplicates.find_by_vendor_raw(session, invoice)
        duplicate_invoice_id = original.id if original else None

    # V008: re-assert the stage-2 file-hash gate at validation time.
    duplicate_document_id = None
    document = await session.get(Document, invoice.document_id)
    if document is not None and document.duplicate_of_id is not None:
        duplicate_document_id = document.duplicate_of_id

    vendor_totals: list[Decimal] = []
    if invoice.vendor_id:
        vendor_totals = [
            total
            for total in (
                await session.execute(
                    select(Invoice.total)
                    .where(
                        Invoice.vendor_id == invoice.vendor_id,
                        Invoice.id != invoice.id,
                        Invoice.total.is_not(None),
                        Invoice.status.in_(["pushed", "approved", "validated"]),
                    )
                    .order_by(Invoice.created_at.desc())
                    .limit(50)
                )
            ).scalars()
            if total is not None
        ]

    return ValidationContext(
        invoice=invoice,
        line_items=line_items,
        vendor=vendor,
        gl_account=gl_account,
        home_currency=connection.home_currency if connection else None,
        multicurrency_enabled=bool(connection and connection.multicurrency_enabled),
        duplicate_invoice_id=duplicate_invoice_id,
        duplicate_document_id=duplicate_document_id,
        vendor_totals=vendor_totals,
    )


async def persist(
    session: AsyncSession, invoice_id: uuid.UUID, report: ValidationReport
) -> None:
    """Write every outcome, replacing any prior run for this invoice.

    Re-running validation is idempotent — the stage handler may execute more than
    once (at-least-once delivery), and a second run must leave one row per rule,
    not two.
    """
    existing = {
        row.rule_code: row
        for row in (
            await session.execute(
                select(ValidationResult).where(ValidationResult.invoice_id == invoice_id)
            )
        ).scalars()
    }

    for outcome in report.outcomes:
        row = existing.get(outcome.code)
        if row is None:
            session.add(
                ValidationResult(
                    invoice_id=invoice_id,
                    rule_code=outcome.code,
                    severity=outcome.severity,
                    passed=outcome.passed,
                    message=outcome.message,
                    details=outcome.details,
                )
            )
        else:
            row.severity = outcome.severity
            row.passed = outcome.passed
            row.message = outcome.message
            row.details = outcome.details


async def validate(
    session: AsyncSession, invoice: Invoice, *, realm_id: str | None = None
) -> ValidationReport:
    """Build the context, run the rules, persist the outcomes."""
    ctx = await build_context(session, invoice, realm_id=realm_id)
    report = evaluate(ctx)
    await persist(session, invoice.id, report)

    log.info(
        "validation.completed",
        invoice_id=str(invoice.id),
        passed=report.passed,
        errors=len(report.errors),
        warnings=len(report.warnings),
    )
    return report

"""Tests for the deterministic rule engine (PROJECT.md §8).

`evaluate()` is a pure function over a pre-loaded context, so every scenario here
is built by hand with no database. That is the whole reason the engine is split
that way — the rules that decide whether money moves should be testable without
infrastructure.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.db.enums import Severity
from app.db.models import GLAccount, Invoice, InvoiceLineItem, Vendor
from app.validation.rules import (
    ValidationContext,
    evaluate,
    tolerance_for,
    within_tolerance,
)

TODAY = date(2026, 8, 25)


def make_invoice(**overrides) -> Invoice:
    defaults = dict(
        id=uuid4(),
        document_id=uuid4(),
        vendor_raw="ACME OFFICE SUPPLIES LLC",
        invoice_number="ACME-2026-0417",
        invoice_date=date(2026, 7, 14),
        due_date=date(2026, 8, 13),
        currency="USD",
        subtotal=Decimal("977.00"),
        tax=Decimal("83.05"),
        shipping=Decimal("25.00"),
        discount=Decimal("50.00"),
        total=Decimal("1035.05"),
        page_start=1,
        page_end=1,
    )
    defaults.update(overrides)
    return Invoice(**defaults)


def make_items(*amounts: str) -> list[InvoiceLineItem]:
    return [
        InvoiceLineItem(
            id=uuid4(),
            invoice_id=uuid4(),
            line_no=index,
            page_no=1,
            description=f"Item {index}",
            amount=Decimal(value),
        )
        for index, value in enumerate(amounts, start=1)
    ]


def make_context(**overrides) -> ValidationContext:
    invoice = overrides.pop("invoice", None) or make_invoice()
    defaults = dict(
        invoice=invoice,
        line_items=make_items("510.00", "359.00", "108.00"),
        home_currency="USD",
        today=TODAY,
    )
    defaults.update(overrides)
    return ValidationContext(**defaults)


def outcome(ctx: ValidationContext, code: str):
    report = evaluate(ctx)
    found = next(o for o in report.outcomes if o.code == code)
    return found


def postable_account() -> GLAccount:
    return GLAccount(
        id=uuid4(), realm_id="r1", qbo_account_id="64",
        name="Office Supplies", active=True, is_postable=True,
    )


def fully_coded_context(**overrides) -> ValidationContext:
    """A context that clears every ERROR rule.

    Needed whenever a test asserts on WARN-only behaviour: the default fixture
    has no GL account, so V010 fails and would mask whether a warning blocks.
    """
    account = postable_account()
    invoice = overrides.pop("invoice", None) or make_invoice()
    invoice.gl_account_id = account.id
    return make_context(invoice=invoice, gl_account=account, **overrides)


# ══════════════════════════════════════════════════════════════════════════════
# Tolerance
# ══════════════════════════════════════════════════════════════════════════════
class TestTolerance:
    def test_small_invoice_uses_the_absolute_floor(self):
        # 0.5% of 40.00 is 0.20 — but the floor is 0.02, and the larger wins.
        assert tolerance_for(Decimal("40.00")) == Decimal("0.20")

    def test_tiny_amount_falls_back_to_two_cents(self):
        assert tolerance_for(Decimal("1.00")) == Decimal("0.02")

    def test_large_invoice_scales_proportionally(self):
        assert tolerance_for(Decimal("1000000")) == Decimal("5000.000")

    def test_tolerance_is_symmetric(self):
        assert within_tolerance(Decimal("100.02"), Decimal("100.00"))
        assert within_tolerance(Decimal("99.98"), Decimal("100.00"))

    def test_negative_reference_uses_magnitude(self):
        assert tolerance_for(Decimal("-1000.00")) == Decimal("5.00000")


# ══════════════════════════════════════════════════════════════════════════════
# V001 — line items sum to subtotal
# ══════════════════════════════════════════════════════════════════════════════
class TestV001:
    def test_passes_when_lines_sum_to_subtotal(self):
        assert outcome(make_context(), "V001").passed

    def test_fails_when_a_line_is_missing(self):
        ctx = make_context(line_items=make_items("510.00", "359.00"))
        result = outcome(ctx, "V001")
        assert not result.passed
        assert result.severity is Severity.ERROR
        assert result.details["difference"] == "-108.00"

    def test_passes_with_no_line_items(self):
        assert outcome(make_context(line_items=[]), "V001").passed

    def test_falls_back_to_total_when_no_subtotal_and_no_tax(self):
        invoice = make_invoice(
            subtotal=None, tax=None, shipping=None, discount=None, total=Decimal("977.00")
        )
        assert outcome(make_context(invoice=invoice), "V001").passed

    def test_does_not_fall_back_to_total_when_tax_present(self):
        # With tax on the invoice, total != line sum is expected, so the rule
        # must decline to compare rather than report a false failure.
        invoice = make_invoice(subtotal=None, tax=Decimal("83.05"))
        assert outcome(make_context(invoice=invoice), "V001").passed


# ══════════════════════════════════════════════════════════════════════════════
# V002 — subtotal + tax + shipping − discount == total
# ══════════════════════════════════════════════════════════════════════════════
class TestV002:
    def test_passes_on_consistent_totals(self):
        assert outcome(make_context(), "V002").passed

    def test_catches_an_inflated_total(self):
        ctx = make_context(invoice=make_invoice(total=Decimal("9999.99")))
        result = outcome(ctx, "V002")
        assert not result.passed
        assert result.details["computed"] == "1035.05"

    def test_discount_is_subtracted_not_added(self):
        invoice = make_invoice(
            subtotal=Decimal("100.00"), tax=Decimal("0"), shipping=Decimal("0"),
            discount=Decimal("10.00"), total=Decimal("90.00"),
        )
        assert outcome(make_context(invoice=invoice, line_items=[]), "V002").passed

    def test_derives_subtotal_from_lines_when_absent(self):
        invoice = make_invoice(
            subtotal=None, tax=Decimal("83.05"), shipping=Decimal("25.00"),
            discount=Decimal("50.00"), total=Decimal("1035.05"),
        )
        assert outcome(make_context(invoice=invoice), "V002").passed

    def test_rounding_within_tolerance_passes(self):
        invoice = make_invoice(total=Decimal("1035.06"))
        assert outcome(make_context(invoice=invoice), "V002").passed


# ══════════════════════════════════════════════════════════════════════════════
# V003 / V004 / V005 — fields and dates
# ══════════════════════════════════════════════════════════════════════════════
class TestFieldsAndDates:
    @pytest.mark.parametrize(
        "field_name", ["invoice_number", "invoice_date", "total", "currency"]
    )
    def test_v003_flags_each_missing_required_field(self, field_name):
        ctx = make_context(invoice=make_invoice(**{field_name: None}))
        result = outcome(ctx, "V003")
        assert not result.passed
        assert field_name in result.details["missing"]

    def test_v003_accepts_a_matched_vendor_without_raw_name(self):
        vendor_id = uuid4()
        ctx = make_context(invoice=make_invoice(vendor_raw=None, vendor_id=vendor_id))
        assert outcome(ctx, "V003").passed

    def test_v004_rejects_a_future_invoice_date(self):
        ctx = make_context(invoice=make_invoice(invoice_date=TODAY + timedelta(days=5)))
        assert not outcome(ctx, "V004").passed

    def test_v004_allows_one_day_of_timezone_slack(self):
        ctx = make_context(invoice=make_invoice(invoice_date=TODAY + timedelta(days=1)))
        assert outcome(ctx, "V004").passed

    def test_v005_warns_when_due_precedes_invoice_date(self):
        ctx = fully_coded_context(
            invoice=make_invoice(invoice_date=date(2026, 7, 14), due_date=date(2026, 7, 1))
        )
        result = outcome(ctx, "V005")
        assert not result.passed
        assert result.severity is Severity.WARN
        # A warning must not block the push.
        assert evaluate(ctx).passed


# ══════════════════════════════════════════════════════════════════════════════
# V006 — currency
# ══════════════════════════════════════════════════════════════════════════════
class TestV006:
    def test_accepts_a_valid_matching_currency(self):
        assert outcome(make_context(), "V006").passed

    def test_rejects_a_non_iso_code(self):
        ctx = make_context(invoice=make_invoice(currency="XYZ"))
        assert not outcome(ctx, "V006").passed

    def test_rejects_a_mismatch_against_home_currency(self):
        ctx = make_context(invoice=make_invoice(currency="EUR"), home_currency="USD")
        assert not outcome(ctx, "V006").passed

    def test_allows_a_mismatch_when_multicurrency_is_enabled(self):
        ctx = make_context(
            invoice=make_invoice(currency="EUR"),
            home_currency="USD",
            multicurrency_enabled=True,
        )
        assert outcome(ctx, "V006").passed

    def test_vendor_currency_overrides_home_currency(self):
        # QuickBooks pins a vendor to one currency; billing them in another is
        # rejected at the API even with multi-currency on.
        vendor = Vendor(
            id=uuid4(), realm_id="r1", qbo_vendor_id="9",
            display_name="Globex", normalized_name="GLOBEX", currency="GBP",
        )
        ctx = make_context(
            invoice=make_invoice(currency="EUR"),
            vendor=vendor,
            home_currency="USD",
            multicurrency_enabled=True,
        )
        result = outcome(ctx, "V006")
        assert not result.passed
        assert result.details["expected"] == "GBP"


# ══════════════════════════════════════════════════════════════════════════════
# V007 / V008 — duplicates
# ══════════════════════════════════════════════════════════════════════════════
class TestDuplicates:
    def test_v007_blocks_a_repeated_invoice_number(self):
        existing = uuid4()
        result = outcome(make_context(duplicate_invoice_id=existing), "V007")
        assert not result.passed
        assert result.severity is Severity.ERROR
        assert result.details["existing_invoice_id"] == str(existing)

    def test_v007_passes_when_unique(self):
        assert outcome(make_context(), "V007").passed

    def test_v008_blocks_a_repeated_file_hash(self):
        assert not outcome(make_context(duplicate_document_id=uuid4()), "V008").passed

    def test_a_duplicate_blocks_the_whole_report(self):
        assert not evaluate(make_context(duplicate_invoice_id=uuid4())).passed


# ══════════════════════════════════════════════════════════════════════════════
# V009 — sign checks
# ══════════════════════════════════════════════════════════════════════════════
class TestV009:
    def test_passes_on_a_normal_positive_invoice(self):
        assert outcome(make_context(), "V009").passed

    def test_rejects_a_zero_total(self):
        ctx = make_context(
            invoice=make_invoice(
                subtotal=Decimal("0"), tax=Decimal("0"), shipping=Decimal("0"),
                discount=Decimal("0"), total=Decimal("0"),
            ),
            line_items=[],
        )
        assert not outcome(ctx, "V009").passed

    def test_rejects_negative_lines_on_a_normal_invoice(self):
        ctx = make_context(line_items=make_items("510.00", "-359.00", "108.00"))
        result = outcome(ctx, "V009")
        assert not result.passed
        assert result.details["negative_lines"][0]["line_no"] == 2

    def test_allows_negatives_on_a_credit_memo(self):
        invoice = make_invoice(memo="Credit memo for returned goods")
        ctx = make_context(invoice=invoice, line_items=make_items("-510.00"))
        assert outcome(ctx, "V009").passed

    def test_a_negative_total_is_treated_as_a_credit_memo(self):
        invoice = make_invoice(total=Decimal("-100.00"))
        ctx = make_context(invoice=invoice, line_items=make_items("-100.00"))
        assert outcome(ctx, "V009").passed


# ══════════════════════════════════════════════════════════════════════════════
# V010 — GL account
# ══════════════════════════════════════════════════════════════════════════════
class TestV010:
    def _account(self, **overrides) -> GLAccount:
        defaults = dict(
            id=uuid4(), realm_id="r1", qbo_account_id="64",
            name="Office Supplies", active=True, is_postable=True,
        )
        defaults.update(overrides)
        return GLAccount(**defaults)

    def test_fails_when_unassigned(self):
        assert not outcome(make_context(), "V010").passed

    def test_passes_for_an_active_postable_account(self):
        account = self._account()
        ctx = make_context(
            invoice=make_invoice(gl_account_id=account.id), gl_account=account
        )
        assert outcome(ctx, "V010").passed

    def test_rejects_an_inactive_account(self):
        account = self._account(active=False)
        ctx = make_context(
            invoice=make_invoice(gl_account_id=account.id), gl_account=account
        )
        assert not outcome(ctx, "V010").passed

    def test_rejects_a_non_postable_account(self):
        account = self._account(is_postable=False)
        ctx = make_context(
            invoice=make_invoice(gl_account_id=account.id), gl_account=account
        )
        assert not outcome(ctx, "V010").passed


# ══════════════════════════════════════════════════════════════════════════════
# V011 — history outlier
# ══════════════════════════════════════════════════════════════════════════════
class TestV011:
    def test_stays_quiet_without_enough_history(self):
        ctx = make_context(vendor_totals=[Decimal("100"), Decimal("110")])
        assert outcome(ctx, "V011").passed

    def test_flags_an_invoice_far_above_the_median(self):
        ctx = make_context(
            invoice=make_invoice(total=Decimal("50000.00")),
            vendor_totals=[Decimal("900"), Decimal("1000"), Decimal("1100"), Decimal("1050")],
        )
        result = outcome(ctx, "V011")
        assert not result.passed
        assert result.severity is Severity.WARN

    def test_accepts_an_in_family_amount(self):
        ctx = make_context(
            vendor_totals=[Decimal("900"), Decimal("1000"), Decimal("1100"), Decimal("1050")],
        )
        assert outcome(ctx, "V011").passed

    def test_outlier_only_warns_and_does_not_block(self):
        # V001/V002 are kept consistent so the only failure is the V011 warning.
        invoice = make_invoice(
            subtotal=Decimal("50000.00"), tax=Decimal("0"), shipping=Decimal("0"),
            discount=Decimal("0"), total=Decimal("50000.00"),
        )
        ctx = fully_coded_context(
            invoice=invoice,
            line_items=make_items("50000.00"),
            vendor_totals=[Decimal("900"), Decimal("1000"), Decimal("1100"), Decimal("1050")],
        )
        report = evaluate(ctx)
        assert report.passed
        assert any(o.code == "V011" for o in report.warnings)


# ══════════════════════════════════════════════════════════════════════════════
# V012 — per-line arithmetic
# ══════════════════════════════════════════════════════════════════════════════
class TestV012:
    def _line(self, qty: str, unit: str, amount: str) -> InvoiceLineItem:
        return InvoiceLineItem(
            id=uuid4(), invoice_id=uuid4(), line_no=1, page_no=1,
            description="Widget", quantity=Decimal(qty),
            unit_price=Decimal(unit), amount=Decimal(amount),
        )

    def test_passes_when_the_line_multiplies_out(self):
        ctx = make_context(line_items=[self._line("12", "42.50", "510.00")])
        assert outcome(ctx, "V012").passed

    def test_warns_when_it_does_not(self):
        ctx = make_context(line_items=[self._line("12", "42.50", "999.00")])
        result = outcome(ctx, "V012")
        assert not result.passed
        assert result.severity is Severity.WARN
        assert result.details["mismatches"][0]["expected"] == "510.00"

    def test_skips_lines_missing_quantity_or_price(self):
        ctx = make_context(line_items=make_items("510.00"))
        assert outcome(ctx, "V012").passed


# ══════════════════════════════════════════════════════════════════════════════
# Report-level behaviour
# ══════════════════════════════════════════════════════════════════════════════
class TestReport:
    def test_every_rule_reports_exactly_once(self):
        report = evaluate(make_context())
        codes = [o.code for o in report.outcomes]
        assert codes == [f"V{n:03d}" for n in range(1, 13)]
        assert len(set(codes)) == len(codes)

    def test_a_clean_invoice_passes_everything_except_gl(self):
        # V010 fails because no GL account is assigned yet at this stage.
        report = evaluate(make_context())
        assert [o.code for o in report.errors] == ["V010"]

    def test_summary_names_the_failing_codes(self):
        report = evaluate(make_context(invoice=make_invoice(total=Decimal("9999.99"))))
        assert "V002" in report.summary()

    def test_money_never_becomes_float(self):
        report = evaluate(make_context(line_items=make_items("510.00", "359.00")))
        result = next(o for o in report.outcomes if o.code == "V001")
        # Serialised as an exact decimal string, not 0.30000000000000004.
        assert result.details["line_item_sum"] == "869.00"

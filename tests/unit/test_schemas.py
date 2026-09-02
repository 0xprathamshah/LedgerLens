"""Extraction-schema tests (PROJECT.md §4.1).

The money parser matters more than it looks: invoices carry `$1,234.56`,
`1.234,56`, `(500.00)` for credits, and stray whitespace. Anything that reaches
`Decimal` wrong reaches QuickBooks wrong.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.llm.schemas import (
    ExtractedInvoice,
    ExtractedLineItem,
    GLCodingResult,
    response_format_for,
)


class TestMoneyParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1234.56", Decimal("1234.56")),
            ("1,234.56", Decimal("1234.56")),
            ("$1,234.56", Decimal("1234.56")),
            ("  99.00  ", Decimal("99.00")),
            ("0", Decimal("0")),
            (1234.56, Decimal("1234.56")),
            (1234, Decimal("1234")),
            ("(500.00)", Decimal("-500.00")),  # accounting negative
            ("-500.00", Decimal("-500.00")),
            ("USD 42.00", Decimal("42.00")),
            (None, None),
            ("", None),
            ("N/A", None),
        ],
    )
    def test_money_variants(self, raw: object, expected: Decimal | None) -> None:
        invoice = ExtractedInvoice.model_validate({"total": raw})
        assert invoice.total == expected

    def test_float_input_avoids_binary_artefacts(self) -> None:
        invoice = ExtractedInvoice.model_validate({"total": 0.1})
        assert invoice.total == Decimal("0.1")
        assert str(invoice.total) == "0.1"


class TestDateParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2026-03-15", date(2026, 3, 15)),
            ("03/15/2026", date(2026, 3, 15)),
            ("March 15, 2026", date(2026, 3, 15)),
            ("15-Mar-2026", date(2026, 3, 15)),
            ("not a date", None),
            ("", None),
            (None, None),
        ],
    )
    def test_date_variants(self, raw: object, expected: date | None) -> None:
        invoice = ExtractedInvoice.model_validate({"invoice_date": raw})
        assert invoice.invoice_date == expected


class TestCurrencyNormalisation:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("usd", "USD"), ("USD", "USD"), ("$", "USD"), ("€", "EUR"), ("₹", "INR"),
         ("dollars", None), ("", None)],
    )
    def test_currency_variants(self, raw: str, expected: str | None) -> None:
        invoice = ExtractedInvoice.model_validate({"currency": raw})
        assert invoice.currency == expected


class TestStrictness:
    def test_unknown_fields_are_rejected(self) -> None:
        """A hallucinated field is a schema violation, not a bonus."""
        with pytest.raises(ValidationError, match="extra_forbidden"):
            ExtractedInvoice.model_validate({"total": "10.00", "invented_field": "x"})

    def test_confidence_must_be_in_range(self) -> None:
        with pytest.raises(ValidationError):
            GLCodingResult.model_validate(
                {"suggestions": [{"gl_account_id": "42", "confidence": 1.5, "reason": "x"}]}
            )

    def test_line_items_parse(self) -> None:
        invoice = ExtractedInvoice.model_validate(
            {
                "vendor_name": "Acme Corp",
                "total": "220.00",
                "line_items": [
                    {"line_no": 1, "description": "Widget", "quantity": "2",
                     "unit_price": "$100.00", "amount": "$200.00"},
                    {"line_no": 2, "description": "Shipping", "amount": "20.00"},
                ],
            }
        )
        assert len(invoice.line_items) == 2
        assert invoice.line_items[0].amount == Decimal("200.00")
        assert invoice.line_items[1].unit_price is None


class TestResponseFormat:
    def test_strict_schema_is_hardened(self) -> None:
        """OpenRouter strict mode requires additionalProperties:false and every
        property listed in `required` on every object."""
        fmt = response_format_for(ExtractedInvoice, "extracted_invoice")

        assert fmt["type"] == "json_schema"
        assert fmt["json_schema"]["strict"] is True

        schema = fmt["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"].keys())

        # Nested $defs (line items) must be hardened too.
        for definition in schema.get("$defs", {}).values():
            if definition.get("type") == "object":
                assert definition["additionalProperties"] is False

    def test_line_item_schema_is_hardened(self) -> None:
        fmt = response_format_for(ExtractedLineItem, "line_item")
        schema = fmt["json_schema"]["schema"]
        assert schema["additionalProperties"] is False

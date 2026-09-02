"""Strict JSON contracts for every LLM call (PROJECT.md §4.1).

These Pydantic models are the single source of truth: they generate the
`json_schema` sent to OpenRouter *and* validate what comes back. Nothing
downstream ever sees unvalidated model output.

Money arrives as a string and is parsed to `Decimal`. Models emit `"1234.56"` and
`"1,234.56"` and `"$1,234.56"`; letting JSON parse those as floats would introduce
binary rounding error before validation (§8) ever runs.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_CURRENCY_NOISE = re.compile(r"[^\d.\-]")
_PARENTHESISED = re.compile(r"^\(.*\)$")


def _to_decimal(value: Any) -> Decimal | None:
    """Parse messy invoice money into an exact Decimal. `(1,234.56)` is negative."""
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int,)):
        return Decimal(value)
    if isinstance(value, float):
        # Route through str so we get the shortest repr, not the binary artefact.
        return Decimal(str(value))

    raw = str(value).strip()
    negative = bool(_PARENTHESISED.match(raw)) or raw.lstrip().startswith("-")
    cleaned = _CURRENCY_NOISE.sub("", raw).lstrip("-")
    if not cleaned or cleaned == ".":
        return None
    try:
        parsed = Decimal(cleaned)
    except InvalidOperation:
        return None
    return -parsed if negative else parsed


MoneyField = Annotated[Decimal | None, Field(default=None)]


class StrictModel(BaseModel):
    """Reject unknown keys: a model inventing a field is a schema violation, not a
    bonus. Silent acceptance is how hallucinated data reaches the ledger."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ══════════════════════════════════════════════════════════════════════════════
# Invoice extraction
# ══════════════════════════════════════════════════════════════════════════════
class ExtractedLineItem(StrictModel):
    line_no: int = Field(description="1-based position of this line on the invoice")
    page_no: int | None = Field(default=None, description="Source page number, 1-based")
    description: str | None = Field(default=None, max_length=2000)
    quantity: Decimal | None = None
    unit_price: MoneyField
    amount: MoneyField

    _parse_money = field_validator("quantity", "unit_price", "amount", mode="before")(
        lambda v: _to_decimal(v)
    )


class ExtractedInvoice(StrictModel):
    """The full header + lines contract. Used for single-call extraction and for
    chunk 1 of a chunked extraction."""

    vendor_name: str | None = Field(default=None, max_length=500)
    invoice_number: str | None = Field(default=None, max_length=128)
    invoice_date: date | None = None
    due_date: date | None = None
    currency: str | None = Field(default=None, description="ISO-4217, e.g. USD")
    po_number: str | None = Field(default=None, max_length=128)
    memo: str | None = Field(default=None, max_length=2000)

    subtotal: MoneyField
    tax: MoneyField
    shipping: MoneyField
    discount: MoneyField
    total: MoneyField

    line_items: list[ExtractedLineItem] = Field(default_factory=list)

    _parse_money = field_validator(
        "subtotal", "tax", "shipping", "discount", "total", mode="before"
    )(lambda v: _to_decimal(v))

    @field_validator("currency", mode="before")
    @classmethod
    def _normalise_currency(cls, v: Any) -> str | None:
        if not v:
            return None
        code = str(v).strip().upper()
        symbol_map = {"$": "USD", "£": "GBP", "€": "EUR", "₹": "INR", "¥": "JPY"}
        code = symbol_map.get(code, code)
        return code if re.fullmatch(r"[A-Z]{3}", code) else None

    @field_validator("invoice_date", "due_date", mode="before")
    @classmethod
    def _parse_date(cls, v: Any) -> Any:
        if v in (None, "", "null", "N/A"):
            return None
        if isinstance(v, date):
            return v
        from dateutil import parser as date_parser

        try:
            # dayfirst=False: invoice dates are overwhelmingly US-format in QBO
            # contexts. Ambiguous dates are caught by V004/V005 in validation.
            return date_parser.parse(str(v), dayfirst=False, fuzzy=False).date()
        except (ValueError, OverflowError):
            return None


class ExtractedLineItemsOnly(StrictModel):
    """Contract for chunks 2..N (PROJECT.md §5.4).

    Continuation chunks return line items only. They also echo back the invoice
    number and vendor they *believe* they are inside, which powers the cross-chunk
    agreement check — a mismatch means segmentation split the document wrongly and
    the invoice goes to review rather than being silently merged.
    """

    invoice_number_seen: str | None = Field(
        default=None, description="Invoice number visible on these pages, if any"
    )
    vendor_name_seen: str | None = Field(default=None, max_length=500)
    line_items: list[ExtractedLineItem] = Field(default_factory=list)
    subtotal: MoneyField
    tax: MoneyField
    shipping: MoneyField
    discount: MoneyField
    total: MoneyField

    _parse_money = field_validator(
        "subtotal", "tax", "shipping", "discount", "total", mode="before"
    )(lambda v: _to_decimal(v))


# ══════════════════════════════════════════════════════════════════════════════
# Document classification — is this even an invoice?
# ══════════════════════════════════════════════════════════════════════════════
class DocumentClassification(StrictModel):
    is_invoice: bool
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = Field(max_length=300, description="One line, plain language")


# ══════════════════════════════════════════════════════════════════════════════
# Segmentation (PROJECT.md §5.2a)
# ══════════════════════════════════════════════════════════════════════════════
class InvoiceBoundary(StrictModel):
    page_start: int = Field(ge=1)
    page_end: int = Field(ge=1)
    invoice_number: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)


class SegmentationResult(StrictModel):
    boundaries: list[InvoiceBoundary]
    reason: str = Field(max_length=500)


# ══════════════════════════════════════════════════════════════════════════════
# GL coding (PROJECT.md §7)
# ══════════════════════════════════════════════════════════════════════════════
class GLCodingSuggestion(StrictModel):
    line_no: int | None = Field(
        default=None, description="Null means the code applies to the whole invoice"
    )
    gl_account_id: str = Field(description="Must be one of the supplied account IDs")
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str = Field(max_length=300, description="One line, plain language")


class GLCodingResult(StrictModel):
    suggestions: list[GLCodingSuggestion]


# ══════════════════════════════════════════════════════════════════════════════
# OpenRouter schema wire format
# ══════════════════════════════════════════════════════════════════════════════
def response_format_for(model_cls: type[BaseModel], name: str) -> dict[str, Any]:
    """Build the `response_format` block for a strict structured-output call."""
    schema = model_cls.model_json_schema()
    _harden(schema)
    return {
        "type": "json_schema",
        "json_schema": {"name": name, "strict": True, "schema": schema},
    }


def _harden(node: Any) -> None:
    """Strict mode requires `additionalProperties: false` on every object and every
    property listed in `required`. Pydantic omits optional fields from `required`,
    so we add them back with null unions already permitted by the schema."""
    if isinstance(node, dict):
        if node.get("type") == "object" and "properties" in node:
            node["additionalProperties"] = False
            node["required"] = list(node["properties"].keys())
        for value in node.values():
            _harden(value)
    elif isinstance(node, list):
        for item in node:
            _harden(item)


SchemaName = Literal[
    "extracted_invoice", "line_items_only", "segmentation", "gl_coding", "document_classification"
]

SCHEMA_REGISTRY: dict[str, type[BaseModel]] = {
    "extracted_invoice": ExtractedInvoice,
    "line_items_only": ExtractedLineItemsOnly,
    "segmentation": SegmentationResult,
    "gl_coding": GLCodingResult,
    "document_classification": DocumentClassification,
}

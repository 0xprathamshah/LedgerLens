"""Prompt text for every LLM call (PROJECT.md §4, §5.4, §7).

Kept in one module so the wording is reviewable in a single diff. Prompt changes
alter extraction behaviour as surely as code changes do, and a prompt edited
inline at a call site is a prompt nobody reviews.

Three principles run through all of these:

* **Transcribe, do not compute.** The model reports what the document says. It
  never adds up a column, never infers a missing total, never "fixes" arithmetic.
  Validation (§8) is deterministic code and needs the document's own numbers to
  compare against — a model that silently corrected a total would hide exactly
  the error we are trying to catch.
* **Null over guess.** A missing field is a fact worth recording. A plausible
  invention is a wrong bill.
* **Verbatim strings.** Money is returned as it appears (`"1,234.56"`), so the
  Decimal parser sees the original digits rather than a float round-trip.
"""

from __future__ import annotations

EXTRACTION_SYSTEM = """\
You extract structured data from vendor invoices for an accounts-payable system.

Return ONLY JSON matching the supplied schema. No prose, no markdown fences.

Rules:
1. Transcribe what the document says. Never calculate, never correct, never infer
   a value that is not printed. If the invoice's own arithmetic is wrong, report
   its wrong numbers — a downstream validator is responsible for catching that.
2. If a field is not present, return null. Do not guess. Do not substitute a
   similar-looking value from elsewhere on the page.
3. Money: return the number exactly as printed, as a string, without the currency
   symbol. Keep the decimal separator. A parenthesised amount such as (500.00)
   means negative.
4. vendor_name is the party ISSUING the invoice (the payee, usually in the
   letterhead) — never the customer being billed. If both appear, pick the one
   the "Remit to" / "Pay to" details belong to.
5. invoice_number is the vendor's own identifier for this invoice. Do not confuse
   it with a purchase-order number, account number, or customer number.
6. Dates: return ISO format YYYY-MM-DD. If a date is ambiguous, prefer the
   interpretation consistent with the other dates on the document.
7. line_items: one entry per billed line, in the order printed, numbered from 1.
   Do not include subtotal, tax, shipping, discount or total rows as line items —
   those belong in their own fields. Skip decorative or empty rows.
8. currency: the ISO-4217 code (USD, EUR, GBP, INR...). Infer it from an
   unambiguous symbol if no code is printed; return null if genuinely unclear.
"""

CONTINUATION_SYSTEM = """\
You are extracting the CONTINUATION of an invoice that began on earlier pages.

Return ONLY JSON matching the supplied schema. No prose, no markdown fences.

You are shown later pages of one invoice. Extract the line items on THESE pages
only — items from earlier pages have already been captured and must not be
repeated.

Rules:
1. Transcribe exactly. Never calculate or correct.
2. line_no continues the numbering from the previous pages: the first item you
   see is the "starting line number" given below, not 1.
3. Report totals (subtotal, tax, shipping, discount, total) ONLY if they are
   printed on these pages. Otherwise return null — a totals block usually appears
   only on the final page.
4. Report the invoice number and vendor name you actually see on these pages in
   `invoice_number_seen` and `vendor_name_seen`. If neither appears, return null
   for them. Do NOT copy the values from the context header below: that field is
   a cross-check on whether these pages truly belong to this invoice, and copying
   it would defeat the check.
"""


def continuation_context(
    *,
    vendor_name: str | None,
    invoice_number: str | None,
    currency: str | None,
    column_headers: str | None,
    starting_line_no: int,
) -> str:
    """Compact context header for chunks 2..N (PROJECT.md §5.4).

    Deliberately small — it is charged against the continuation token budget, and
    every token spent here is a token not available for line items.
    """
    lines = ["CONTEXT — the invoice these pages belong to:"]
    if vendor_name:
        lines.append(f"  vendor: {vendor_name}")
    if invoice_number:
        lines.append(f"  invoice number: {invoice_number}")
    if currency:
        lines.append(f"  currency: {currency}")
    if column_headers:
        lines.append(f"  line-item columns: {column_headers}")
    lines.append(f"  starting line number for the first item on these pages: {starting_line_no}")
    return "\n".join(lines)


GL_CODING_SYSTEM = """\
You assign a general-ledger expense account to a vendor invoice.

Return ONLY JSON matching the supplied schema. No prose, no markdown fences.

Rules:
1. gl_account_id MUST be one of the account IDs listed in the ACCOUNTS block.
   Never invent an ID, never return an account name in that field, never return
   an ID that is not in the list. An unlisted ID is a hard failure.
2. Prefer the account this vendor has been coded to before. Consistent coding
   matters more than a marginally better category — the books are compared period
   over period, and a vendor that moves between accounts breaks that comparison.
3. Set confidence honestly, 0 to 1. Below 0.85 sends the invoice to a human,
   which is the right outcome when the coding is genuinely unclear. Do not inflate
   confidence to avoid review.
4. reason: one short line a bookkeeper would find useful. Say what drove the
   choice — the line-item description, the vendor's history, the account name.
5. If the invoice's lines clearly belong to different accounts, return one
   suggestion per line_no. Otherwise return a single suggestion with line_no null,
   meaning it applies to the whole invoice.
"""

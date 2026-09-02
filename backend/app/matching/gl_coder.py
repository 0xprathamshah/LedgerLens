"""GL account coding (PROJECT.md §7, §5.5).

Given an invoice and the real Chart of Accounts from QuickBooks, propose the
expense account to book it against, with a confidence and a one-line reason.

Two cost-and-variance controls shape the design:

* **History short-circuit.** A vendor with three or more consistent past codings
  gets that account proposed directly, and the LLM call becomes a cheap
  confirmation rather than an open-ended decision. Most invoice volume is repeat
  vendors, so this is where the savings live — and consistency matters more than
  a marginally better category, because the books are compared period over
  period.
* **COA pre-filter.** A Chart of Accounts can run to hundreds of rows and would
  blow the 10k token budget on its own (§5.5). Accounts are ranked by trigram
  relevance to the line-item text and capped, but the vendor's historical
  accounts and default account are **always** included regardless of rank — the
  right answer must never be filtered out before the model sees it.

The returned `gl_account_id` is validated against the list we actually supplied.
A hallucinated account ID is a hard failure, not a warning: posting to an account
that does not exist fails at QuickBooks, and posting to one that exists but was
never offered is worse — it succeeds, silently, into the wrong account.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import SchemaViolationError
from app.core.logging import get_logger
from app.db.enums import LLMPurpose, ReviewReason
from app.db.models import GLAccount, Invoice, InvoiceLineItem, Vendor, VendorCodingHistory
from app.llm import prompts
from app.llm.openrouter import ChatRequest, complete_structured
from app.llm.schemas import GLCodingResult
from app.llm.token_budget import count_text_tokens

log = get_logger(__name__)

# §5.5: hard cap on how many accounts reach the prompt.
MAX_ACCOUNTS_IN_PROMPT = 80

# How many past codings to show the model, and how many consistent ones justify
# skipping the open-ended decision entirely.
HISTORY_WINDOW = 3
HISTORY_SHORTCIRCUIT_MIN = 3

# Confidence granted by an unbroken coding history. Deliberately below 1.0: a
# vendor can legitimately start billing for something new, and the reviewer
# should still see a number that admits that.
HISTORY_CONFIDENCE = 0.93

# Accounts that can never receive a bill line. QuickBooks rejects the post, so
# offering them to the model only invites a wasted round trip.
_NON_EXPENSE_TYPES = {"Accounts Receivable", "Accounts Payable", "Bank"}


@dataclass(frozen=True, slots=True)
class AccountOption:
    account_id: uuid.UUID
    qbo_account_id: str
    acct_num: str | None
    name: str
    account_type: str | None
    classification: str | None

    def render(self) -> str:
        parts = [f"id={self.qbo_account_id}"]
        if self.acct_num:
            parts.append(f"num={self.acct_num}")
        parts.append(f"name={self.name}")
        if self.account_type:
            parts.append(f"type={self.account_type}")
        return "  ".join(parts)


@dataclass(frozen=True, slots=True)
class PriorCoding:
    account_id: uuid.UUID
    qbo_account_id: str
    account_name: str
    coded_at: date


@dataclass(slots=True)
class GLCoding:
    """Proposed coding for one invoice, plus optional per-line detail."""

    account_id: uuid.UUID | None
    confidence: float
    reason: str
    source: str  # "history" | "llm" | "vendor_default"
    auto_apply: bool = False
    review_reason: ReviewReason | None = None
    per_line: dict[int, uuid.UUID] = field(default_factory=dict)
    per_line_confidence: dict[int, float] = field(default_factory=dict)
    per_line_reason: dict[int, str] = field(default_factory=dict)


# ══════════════════════════════════════════════════════════════════════════════
# Inputs
# ══════════════════════════════════════════════════════════════════════════════
async def load_accounts(session: AsyncSession, realm_id: str) -> list[AccountOption]:
    """Active, postable expense-capable accounts for this realm."""
    rows = (
        await session.execute(
            select(GLAccount).where(
                GLAccount.realm_id == realm_id,
                GLAccount.active.is_(True),
                GLAccount.is_postable.is_(True),
            )
        )
    ).scalars()

    return [
        AccountOption(
            account_id=row.id,
            qbo_account_id=row.qbo_account_id,
            acct_num=row.acct_num,
            name=row.fully_qualified_name or row.name,
            account_type=row.account_type,
            classification=row.classification,
        )
        for row in rows
        if row.account_type not in _NON_EXPENSE_TYPES
    ]


async def load_history(
    session: AsyncSession, vendor_id: uuid.UUID, *, limit: int = HISTORY_WINDOW
) -> list[PriorCoding]:
    """This vendor's most recent codings, newest first."""
    rows = (
        await session.execute(
            select(VendorCodingHistory, GLAccount)
            .join(GLAccount, GLAccount.id == VendorCodingHistory.gl_account_id)
            .where(VendorCodingHistory.vendor_id == vendor_id)
            .order_by(VendorCodingHistory.coded_at.desc())
            .limit(limit)
        )
    ).all()

    return [
        PriorCoding(
            account_id=account.id,
            qbo_account_id=account.qbo_account_id,
            account_name=account.fully_qualified_name or account.name,
            coded_at=history.coded_at.date(),
        )
        for history, account in rows
    ]


# ══════════════════════════════════════════════════════════════════════════════
# COA pre-filter (PROJECT.md §5.5)
# ══════════════════════════════════════════════════════════════════════════════
def select_accounts(
    accounts: list[AccountOption],
    *,
    line_text: str,
    pinned: set[uuid.UUID],
    limit: int = MAX_ACCOUNTS_IN_PROMPT,
) -> list[AccountOption]:
    """Rank accounts by relevance to the invoice text, keeping pinned ones.

    `pinned` carries the vendor's historical and default accounts. They are
    included unconditionally — filtering out the account this vendor has always
    been coded to would make the pre-filter the cause of a miscoding.
    """
    if len(accounts) <= limit:
        return accounts

    must_keep = [a for a in accounts if a.account_id in pinned]
    rest = [a for a in accounts if a.account_id not in pinned]

    haystack = line_text.lower()[:4000]
    ranked = sorted(
        rest,
        key=lambda a: fuzz.token_set_ratio(a.name.lower(), haystack),
        reverse=True,
    )

    room = max(limit - len(must_keep), 0)
    selected = must_keep + ranked[:room]
    log.info(
        "gl.coa_prefiltered",
        total=len(accounts),
        selected=len(selected),
        pinned=len(must_keep),
    )
    return selected


# ══════════════════════════════════════════════════════════════════════════════
# Coding
# ══════════════════════════════════════════════════════════════════════════════
async def code_invoice(
    session: AsyncSession,
    invoice: Invoice,
    line_items: list[InvoiceLineItem],
    *,
    realm_id: str,
    vendor: Vendor | None,
) -> GLCoding:
    """Propose a GL account for `invoice`."""
    accounts = await load_accounts(session, realm_id)
    if not accounts:
        return GLCoding(
            account_id=None,
            confidence=0.0,
            reason="No postable expense accounts are synced from QuickBooks yet.",
            source="none",
            review_reason=ReviewReason.GL_LOW_CONFIDENCE,
        )

    history = await load_history(session, vendor.id) if vendor else []

    shortcircuit = _history_shortcircuit(history, accounts)
    if shortcircuit is not None:
        log.info(
            "gl.history_shortcircuit",
            vendor=vendor.display_name if vendor else None,
            account=shortcircuit.reason,
        )
        return shortcircuit

    line_text = _line_text(invoice, line_items)
    pinned = {h.account_id for h in history}
    if vendor and vendor.default_gl_account_id:
        pinned.add(vendor.default_gl_account_id)

    offered = select_accounts(accounts, line_text=line_text, pinned=pinned)
    by_qbo_id = {a.qbo_account_id: a for a in offered}

    request = ChatRequest(
        messages=[
            {"role": "system", "content": prompts.GL_CODING_SYSTEM},
            {
                "role": "user",
                "content": _build_prompt(
                    invoice=invoice,
                    line_items=line_items,
                    vendor=vendor,
                    history=history,
                    accounts=offered,
                ),
            },
        ],
        schema_name="gl_coding",
        purpose=LLMPurpose.GL_CODING,
        invoice_id=invoice.id,
        max_output_tokens=1_200,
    )

    try:
        result, meta = await complete_structured(session, request)
    except SchemaViolationError as exc:
        return GLCoding(
            account_id=None,
            confidence=0.0,
            reason=f"The model could not produce a valid coding: {exc}",
            source="llm",
            review_reason=ReviewReason.GL_LOW_CONFIDENCE,
        )

    assert isinstance(result, GLCodingResult)
    return _interpret(result, by_qbo_id, model=meta.model)


def _history_shortcircuit(
    history: list[PriorCoding], accounts: list[AccountOption]
) -> GLCoding | None:
    """Propose the vendor's habitual account when the history is unanimous.

    Requires the account to still be active and postable — a vendor's usual
    account can be deactivated in QuickBooks, and proposing it then would only
    fail later at push time.
    """
    if len(history) < HISTORY_SHORTCIRCUIT_MIN:
        return None

    counts = Counter(h.account_id for h in history[:HISTORY_WINDOW])
    account_id, occurrences = counts.most_common(1)[0]
    if occurrences < HISTORY_SHORTCIRCUIT_MIN:
        return None

    live = {a.account_id for a in accounts}
    if account_id not in live:
        log.info("gl.history_account_inactive", account_id=str(account_id))
        return None

    name = next(h.account_name for h in history if h.account_id == account_id)
    return GLCoding(
        account_id=account_id,
        confidence=HISTORY_CONFIDENCE,
        reason=f"This vendor's last {occurrences} invoices were all coded to {name}.",
        source="history",
        auto_apply=settings.gl_auto_apply_threshold <= HISTORY_CONFIDENCE,
    )


def _interpret(
    result: GLCodingResult, by_qbo_id: dict[str, AccountOption], *, model: str
) -> GLCoding:
    """Validate the model's answer against the accounts we actually offered."""
    if not result.suggestions:
        return GLCoding(
            account_id=None,
            confidence=0.0,
            reason="The model returned no coding suggestion.",
            source="llm",
            review_reason=ReviewReason.GL_LOW_CONFIDENCE,
        )

    invalid = [s.gl_account_id for s in result.suggestions if s.gl_account_id not in by_qbo_id]
    if invalid:
        # A hallucinated account ID is a hard failure (§7). We do not fall back to
        # "closest matching account" — a confident guess at an account nobody
        # offered is exactly the silent miscoding this system exists to prevent.
        log.warning("gl.hallucinated_account", ids=invalid[:5], model=model)
        return GLCoding(
            account_id=None,
            confidence=0.0,
            reason=(
                f"The model proposed account ID(s) {invalid[:3]} that are not in the "
                "supplied Chart of Accounts."
            ),
            source="llm",
            review_reason=ReviewReason.GL_LOW_CONFIDENCE,
        )

    per_line: dict[int, uuid.UUID] = {}
    per_line_conf: dict[int, float] = {}
    per_line_reason: dict[int, str] = {}
    invoice_level = None

    for suggestion in result.suggestions:
        option = by_qbo_id[suggestion.gl_account_id]
        if suggestion.line_no is None:
            invoice_level = (option, suggestion)
        else:
            per_line[suggestion.line_no] = option.account_id
            per_line_conf[suggestion.line_no] = suggestion.confidence
            per_line_reason[suggestion.line_no] = suggestion.reason

    if invoice_level is not None:
        option, suggestion = invoice_level
        confidence = suggestion.confidence
        reason = suggestion.reason
        account_id = option.account_id
    else:
        # Per-line coding only. The invoice-level account is the one covering the
        # most lines, and the invoice-level confidence is the *weakest* line's —
        # the invoice is only as trustworthy as its least certain line.
        counts = Counter(per_line.values())
        account_id = counts.most_common(1)[0][0]
        confidence = min(per_line_conf.values())
        reason = f"Per-line coding across {len(set(per_line.values()))} account(s)."

    return GLCoding(
        account_id=account_id,
        confidence=confidence,
        reason=reason,
        source="llm",
        auto_apply=confidence >= settings.gl_auto_apply_threshold,
        review_reason=(
            None if confidence >= settings.gl_auto_apply_threshold
            else ReviewReason.GL_LOW_CONFIDENCE
        ),
        per_line=per_line,
        per_line_confidence=per_line_conf,
        per_line_reason=per_line_reason,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Prompt assembly
# ══════════════════════════════════════════════════════════════════════════════
def _line_text(invoice: Invoice, line_items: list[InvoiceLineItem]) -> str:
    parts = [item.description or "" for item in line_items]
    if invoice.memo:
        parts.append(invoice.memo)
    return " ".join(p for p in parts if p)


def _build_prompt(
    *,
    invoice: Invoice,
    line_items: list[InvoiceLineItem],
    vendor: Vendor | None,
    history: list[PriorCoding],
    accounts: list[AccountOption],
) -> str:
    blocks: list[str] = []

    blocks.append("INVOICE")
    blocks.append(f"  vendor: {vendor.display_name if vendor else invoice.vendor_raw or 'unknown'}")
    if invoice.invoice_number:
        blocks.append(f"  number: {invoice.invoice_number}")
    if invoice.total is not None:
        blocks.append(f"  total: {invoice.total} {invoice.currency or ''}".rstrip())
    if invoice.memo:
        blocks.append(f"  memo: {invoice.memo[:300]}")

    blocks.append("\nLINE ITEMS")
    for item in line_items[:60]:
        amount = f"{item.amount}" if item.amount is not None else "?"
        blocks.append(f"  {item.line_no}. {(item.description or '(no description)')[:120]} — {amount}")
    if len(line_items) > 60:
        blocks.append(f"  ... and {len(line_items) - 60} more lines")

    blocks.append("\nTHIS VENDOR'S RECENT CODING HISTORY")
    if history:
        for prior in history:
            blocks.append(f"  {prior.coded_at.isoformat()}  {prior.account_name} (id={prior.qbo_account_id})")
    else:
        blocks.append("  (none — this is the first invoice from this vendor)")

    blocks.append("\nACCOUNTS — you must choose gl_account_id from exactly these:")
    for account in accounts:
        blocks.append(f"  {account.render()}")

    prompt = "\n".join(blocks)
    log.debug("gl.prompt_built", tokens=count_text_tokens(prompt), accounts=len(accounts))
    return prompt

"""Invoice extraction: content -> strict JSON (PROJECT.md §4, §5).

Two input modes converge on one schema, so everything downstream is
mode-agnostic:

    LLM Vision   PDF pages -> PNG -> vision model ─┐
                                                    ├─▶ ExtractedInvoice
    Agentic OCR  LlamaParse Markdown -> model ─────┘

Chunking is conditional (§5.3): a 1–3 page invoice costs exactly one call. The
packing machinery engages only when the content budget is genuinely exceeded, and
when it does, chunk 1 carries the header fields while chunks 2..N return line
items only.

**Chunk 1 runs before chunks 2..N**, which then run concurrently. That ordering
is forced by the design, not an oversight: continuation chunks need the vendor,
invoice number and column headers that only chunk 1 can supply (§5.4). Running
them blind would be parallel and wrong.

Merging is deterministic and defensive. Line numbers coming back from the model
are treated as intra-chunk ordering only and are reassigned in page order at
merge time, because a model asked to "continue from line 23" across four
concurrent calls cannot know what the others found.
"""

from __future__ import annotations

import asyncio
import base64
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import OutputTruncatedError
from app.core.logging import get_logger
from app.db.enums import ExtractionMode, LLMPurpose, ReviewReason
from app.llm import prompts
from app.llm.chunker import Chunk, ChunkPlan, Page, plan_chunks
from app.llm.openrouter import ChatRequest, complete_structured
from app.llm.schemas import (
    ExtractedInvoice,
    ExtractedLineItem,
    ExtractedLineItemsOnly,
)
from app.llm.token_budget import (
    content_budget,
    continuation_budget,
    count_text_tokens,
    estimate_image_tokens,
    vision_calibrator,
)
from app.parsing import pdf_utils
from app.parsing.llamaparse import ParsedPage

log = get_logger(__name__)

# Detects the header row of a Markdown line-item table, so continuation chunks
# can be told what the columns mean when the header itself is on an earlier page.
_TABLE_HEADER_RE = re.compile(r"^\|(?P<cells>[^\n]*\|)\s*$", re.MULTILINE)
_COLUMN_WORDS = ("description", "qty", "quantity", "unit", "price", "amount", "item", "rate")


@dataclass(slots=True)
class PageContent:
    """One whole page, in whichever form the chosen mode needs."""

    page_no: int
    token_cost: int
    markdown: str | None = None
    image_png: bytes | None = None

    def to_page(self) -> Page:
        return Page(page_no=self.page_no, token_cost=self.token_cost, content=self.markdown)


@dataclass(slots=True)
class ExtractionOutcome:
    invoice: ExtractedInvoice
    mode: ExtractionMode
    model: str
    chunk_count: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal = Decimal("0")
    conflicts: list[str] = field(default_factory=list)
    needs_review: bool = False
    review_reason: ReviewReason | None = None
    review_detail: str = ""
    oversized_pages: list[int] = field(default_factory=list)

    @property
    def raw_json(self) -> dict[str, Any]:
        return self.invoice.model_dump(mode="json")


# ══════════════════════════════════════════════════════════════════════════════
# Building page content
# ══════════════════════════════════════════════════════════════════════════════
def markdown_pages(parsed: list[ParsedPage], page_numbers: list[int]) -> list[PageContent]:
    """Agentic-OCR path: per-page Markdown, counted with tiktoken."""
    wanted = set(page_numbers)
    return [
        PageContent(
            page_no=p.page_no,
            token_cost=p.token_count or count_text_tokens(p.markdown),
            markdown=p.markdown,
        )
        for p in parsed
        if p.page_no in wanted
    ]


async def vision_pages(
    pdf_bytes: bytes, page_numbers: list[int], *, model: str
) -> list[PageContent]:
    """LLM-Vision path: rendered page images, with a calibrated token estimate.

    The first estimate comes from image geometry; `vision_calibrator` then
    replaces it with the real per-page cost as soon as the API reports one
    (PROJECT.md §5.1). In practice this settles vision chunks at 2–4 pages.
    """
    rendered = await pdf_utils.render_pages(
        pdf_bytes, page_numbers, dpi=settings.vision_render_dpi
    )

    pages: list[PageContent] = []
    for page_no in sorted(rendered):
        png = rendered[page_no]
        width, height = _png_dimensions(png)
        geometric = estimate_image_tokens(width, height)
        pages.append(
            PageContent(
                page_no=page_no,
                token_cost=vision_calibrator.tokens_per_page(model, fallback=geometric),
                image_png=png,
            )
        )
    return pages


def _png_dimensions(png: bytes) -> tuple[int, int]:
    """Read width/height straight from the IHDR chunk — no image library needed."""
    if len(png) >= 24 and png[:8] == b"\x89PNG\r\n\x1a\n":
        return (
            int.from_bytes(png[16:20], "big"),
            int.from_bytes(png[20:24], "big"),
        )
    # Fall back to a Letter page at the configured DPI.
    dpi = settings.vision_render_dpi
    return int(8.5 * dpi), int(11 * dpi)


# ══════════════════════════════════════════════════════════════════════════════
# Extraction
# ══════════════════════════════════════════════════════════════════════════════
@dataclass(slots=True)
class _Usage:
    """Running token/cost total across every attempt, re-plans included.

    A truncated call still burned tokens. Rolling those into the invoice's cost
    is the honest number to stamp on it — `llm_call_log` keeps the per-call
    breakdown for anyone who needs to see where it went.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: Decimal = Decimal("0")

    def absorb(self, meta: Any) -> None:
        self.prompt_tokens += meta.prompt_tokens or 0
        self.completion_tokens += meta.completion_tokens or 0
        self.cost_usd += meta.cost_usd or Decimal("0")

    def apply(self, outcome: ExtractionOutcome) -> ExtractionOutcome:
        outcome.prompt_tokens = self.prompt_tokens
        outcome.completion_tokens = self.completion_tokens
        outcome.cost_usd = self.cost_usd
        return outcome


async def extract(
    session: AsyncSession,
    pages: list[PageContent],
    *,
    mode: ExtractionMode,
    document_id: UUID | None = None,
    invoice_id: UUID | None = None,
) -> ExtractionOutcome:
    """Extract one logical invoice from its pages.

    Plans chunks, runs them, and — if the model runs out of *output* budget
    mid-JSON — re-plans with a smaller per-chunk input budget and tries again.
    """
    if not pages:
        raise ValueError("extract() requires at least one page")

    pages = sorted(pages, key=lambda p: p.page_no)
    page_objs = [p.to_page() for p in pages]
    by_page = {p.page_no: p for p in pages}
    usage = _Usage()

    # Below this a page no longer fits a chunk on its own, which is exactly where
    # shrinking stops buying anything: one page per call is already the finest
    # granularity a page-atomic chunker can produce.
    floor = max((p.token_cost for p in page_objs), default=1) or 1

    first_budget = content_budget()
    cont_budget = continuation_budget()
    max_replans = max(settings.llm_truncation_replan_attempts, 0)

    for replan in range(max_replans + 1):
        plan = plan_chunks(page_objs, first_budget=first_budget, continuation=cont_budget)

        if plan.needs_review:
            # A single page that cannot fit the budget. We never truncate: a
            # dropped line item is a wrong total that reconciles against
            # nothing (§5.3).
            log.warning("extract.page_too_large", pages=plan.oversized_pages)
            return usage.apply(
                ExtractionOutcome(
                    invoice=ExtractedInvoice(),
                    mode=mode,
                    model="",
                    chunk_count=0,
                    needs_review=True,
                    review_reason=ReviewReason.PAGE_TOO_LARGE,
                    review_detail=(
                        f"Page(s) {plan.oversized_pages} exceed the per-call token budget "
                        "even alone. They were not truncated; a human needs to look at them."
                    ),
                    oversized_pages=list(plan.oversized_pages),
                )
            )

        log.info(
            "extract.plan",
            mode=str(mode),
            pages=len(pages),
            plan=plan.describe(),
            replan=replan,
        )

        try:
            return usage.apply(
                await _run_plan(
                    session,
                    plan,
                    by_page,
                    mode=mode,
                    document_id=document_id,
                    invoice_id=invoice_id,
                    usage=usage,
                )
            )
        except OutputTruncatedError as exc:
            # `_is_finest_grain` is checked before shrinking, not after: a budget
            # clamped at the floor can be numerically smaller yet produce the
            # byte-identical plan, and re-running that is a paid call with a
            # guaranteed outcome.
            shrunk = (
                None
                if _is_finest_grain(plan)
                else _shrink_budgets(first_budget, cont_budget, floor=floor)
            )
            if shrunk is None or replan == max_replans:
                # Either there is nothing left to shrink (chunks are already
                # single pages) or the attempt budget is spent. Same principle as
                # PAGE_TOO_LARGE: hand it to a human rather than accept JSON we
                # know is missing line items.
                log.warning(
                    "extract.truncated_escalating",
                    chunks=plan.chunk_count,
                    first_budget=first_budget,
                    replans_used=replan,
                )
                return usage.apply(
                    ExtractionOutcome(
                        invoice=ExtractedInvoice(),
                        mode=mode,
                        model=str(exc.details.get("model") or ""),
                        chunk_count=plan.chunk_count,
                        needs_review=True,
                        review_reason=ReviewReason.EXTRACTION_TRUNCATED,
                        review_detail=(
                            "The model ran out of output tokens before finishing the JSON, "
                            f"even at {plan.chunk_count} chunk(s) of {first_budget} input "
                            "tokens. The response was incomplete and was not accepted — "
                            "line items would be missing. Raise LLM_MAX_OUTPUT_TOKENS or "
                            "split this invoice by hand."
                        ),
                    )
                )

            first_budget, cont_budget = shrunk
            log.warning(
                "extract.truncated_replanning",
                attempt=replan + 1,
                new_first_budget=first_budget,
                new_continuation_budget=cont_budget,
            )

    raise AssertionError("unreachable: the re-plan loop always returns")  # pragma: no cover


def _is_finest_grain(plan: ChunkPlan) -> bool:
    """True when every chunk is a single page — the smallest ask a page-atomic
    chunker can make. Past this point the only lever left is a human."""
    return all(len(chunk.pages) <= 1 for chunk in plan.chunks)


def _shrink_budgets(
    first_budget: int, continuation: int, *, floor: int
) -> tuple[int, int] | None:
    """Next rung down the re-plan ladder, or None when there is no rung left.

    `floor` is the largest single page's cost. Shrinking past it would only turn a
    truncation into a spurious PAGE_TOO_LARGE, and by then every chunk is already
    one page — there are no fewer line items left to ask for.
    """
    if first_budget <= floor:
        return None

    new_first = max(int(first_budget * settings.llm_truncation_replan_factor), floor)
    if new_first >= first_budget:
        return None

    new_continuation = max(new_first - settings.llm_context_header_tokens, floor)
    return new_first, min(new_continuation, new_first)


async def _run_plan(
    session: AsyncSession,
    plan: ChunkPlan,
    by_page: dict[int, PageContent],
    *,
    mode: ExtractionMode,
    document_id: UUID | None,
    invoice_id: UUID | None,
    usage: _Usage,
) -> ExtractionOutcome:
    """Execute one chunk plan. Raises `OutputTruncatedError` for the caller to re-plan."""
    # ── Chunk 1: header fields + its own line items ──
    first_chunk = plan.chunks[0]
    header_result, header_meta = await _extract_header_chunk(
        session,
        first_chunk,
        by_page,
        mode=mode,
        document_id=document_id,
        invoice_id=invoice_id,
        chunk_total=plan.chunk_count,
    )
    usage.absorb(header_meta)

    outcome = ExtractionOutcome(
        invoice=header_result,
        mode=mode,
        model=header_meta.model,
        chunk_count=plan.chunk_count,
    )

    if plan.chunk_count == 1:
        _renumber(outcome.invoice.line_items)
        return outcome

    # ── Chunks 2..N: line items only, concurrently ──
    context = prompts.continuation_context(
        vendor_name=header_result.vendor_name,
        invoice_number=header_result.invoice_number,
        currency=header_result.currency,
        column_headers=_detect_column_headers(first_chunk, by_page),
        starting_line_no=len(header_result.line_items) + 1,
    )

    gate = asyncio.Semaphore(settings.openrouter_max_concurrency)

    async def run(chunk: Chunk) -> tuple[Chunk, ExtractedLineItemsOnly | None, Exception | None]:
        async with gate:
            try:
                result, meta = await _extract_continuation_chunk(
                    session,
                    chunk,
                    by_page,
                    mode=mode,
                    context=context,
                    document_id=document_id,
                    invoice_id=invoice_id,
                    chunk_total=plan.chunk_count,
                )
                usage.absorb(meta)
                return chunk, result, None
            except Exception as exc:
                return chunk, None, exc

    results = await asyncio.gather(*(run(c) for c in plan.chunks[1:]))

    # A failed continuation chunk means missing line items. That is never
    # something to paper over — the merged total would be wrong. Truncation is
    # reported first: it is the one failure the caller can actually act on, and
    # if one chunk overflowed the output budget its siblings likely did too.
    failures = [exc for _chunk, _result, exc in results if exc is not None]
    for exc in failures:
        if isinstance(exc, OutputTruncatedError):
            raise exc from None
    if failures:
        raise failures[0] from None

    _merge(outcome, [(chunk, result) for chunk, result, _ in results if result is not None])
    return outcome


async def _extract_header_chunk(
    session: AsyncSession,
    chunk: Chunk,
    by_page: dict[int, PageContent],
    *,
    mode: ExtractionMode,
    document_id: UUID | None,
    invoice_id: UUID | None,
    chunk_total: int,
):
    content = _build_content(
        chunk,
        by_page,
        mode=mode,
        instruction=(
            "Extract this invoice into the required JSON schema. "
            f"These are pages {chunk.page_start}-{chunk.page_end} of the invoice."
            if chunk_total > 1
            else "Extract this invoice into the required JSON schema."
        ),
    )
    request = ChatRequest(
        messages=[
            {"role": "system", "content": prompts.EXTRACTION_SYSTEM},
            {"role": "user", "content": content},
        ],
        schema_name="extracted_invoice",
        purpose=LLMPurpose.EXTRACTION,
        document_id=document_id,
        invoice_id=invoice_id,
        chunk_index=0,
        chunk_total=chunk_total,
        image_count=_image_count(chunk, by_page, mode),
    )
    result, meta = await complete_structured(session, request)
    assert isinstance(result, ExtractedInvoice)
    return result, meta


async def _extract_continuation_chunk(
    session: AsyncSession,
    chunk: Chunk,
    by_page: dict[int, PageContent],
    *,
    mode: ExtractionMode,
    context: str,
    document_id: UUID | None,
    invoice_id: UUID | None,
    chunk_total: int,
):
    content = _build_content(
        chunk,
        by_page,
        mode=mode,
        instruction=(
            f"{context}\n\n"
            f"These are pages {chunk.page_start}-{chunk.page_end} of that invoice. "
            "Extract the line items printed on these pages."
        ),
    )
    request = ChatRequest(
        messages=[
            {"role": "system", "content": prompts.CONTINUATION_SYSTEM},
            {"role": "user", "content": content},
        ],
        schema_name="line_items_only",
        purpose=LLMPurpose.EXTRACTION,
        document_id=document_id,
        invoice_id=invoice_id,
        chunk_index=chunk.index,
        chunk_total=chunk_total,
        image_count=_image_count(chunk, by_page, mode),
    )
    result, meta = await complete_structured(session, request)
    assert isinstance(result, ExtractedLineItemsOnly)
    return result, meta


def _build_content(
    chunk: Chunk,
    by_page: dict[int, PageContent],
    *,
    mode: ExtractionMode,
    instruction: str,
) -> str | list[dict[str, Any]]:
    """Build the user message: plain text for Markdown, content parts for vision."""
    if mode is ExtractionMode.AGENTIC_OCR:
        body = "\n\n".join(
            f"--- PAGE {p.page_no} ---\n{by_page[p.page_no].markdown or ''}" for p in chunk.pages
        )
        return f"{instruction}\n\n{body}"

    parts: list[dict[str, Any]] = [{"type": "text", "text": instruction}]
    for page in chunk.pages:
        content = by_page[page.page_no]
        if content.image_png is None:
            continue
        encoded = base64.b64encode(content.image_png).decode()
        parts.append({"type": "text", "text": f"--- PAGE {page.page_no} ---"})
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{encoded}"},
            }
        )
    return parts


def _image_count(chunk: Chunk, by_page: dict[int, PageContent], mode: ExtractionMode) -> int:
    if mode is not ExtractionMode.LLM_VISION:
        return 0
    return sum(1 for p in chunk.pages if by_page[p.page_no].image_png is not None)


# ══════════════════════════════════════════════════════════════════════════════
# Merge (PROJECT.md §5.4)
# ══════════════════════════════════════════════════════════════════════════════
def _merge(
    outcome: ExtractionOutcome,
    results: list[tuple[Chunk, ExtractedLineItemsOnly]],
) -> None:
    """Fold continuation chunks into the header result, in page order."""
    invoice = outcome.invoice
    ordered = sorted(results, key=lambda pair: pair[0].index)

    for chunk, result in ordered:
        _check_agreement(outcome, chunk, result, invoice)

        for item in result.line_items:
            if item.page_no is None:
                # Attribute to the chunk's first page rather than leaving it
                # unattributed — the review UI shows line items per page.
                item.page_no = chunk.page_start
            invoice.line_items.append(item)

        # Totals from the last chunk that reports them win: the totals block
        # normally sits at the end of the document. §8 validation then checks the
        # merged line items actually sum to that total, so a merge bug cannot
        # reach QuickBooks unnoticed.
        for field_name in ("subtotal", "tax", "shipping", "discount", "total"):
            value = getattr(result, field_name)
            if value is not None:
                setattr(invoice, field_name, value)

    _dedupe(invoice.line_items)
    _renumber(invoice.line_items)


def _check_agreement(
    outcome: ExtractionOutcome,
    chunk: Chunk,
    result: ExtractedLineItemsOnly,
    invoice: ExtractedInvoice,
) -> None:
    """Cross-chunk agreement check (PROJECT.md §5.4).

    A continuation chunk that reports a *different* invoice number means
    segmentation split the document in the wrong place. Merging anyway would
    staple one vendor's line items onto another vendor's bill, so this goes to
    review rather than being silently overwritten.
    """
    seen = result.invoice_number_seen
    if seen and invoice.invoice_number and _norm(seen) != _norm(invoice.invoice_number):
        conflict = (
            f"pages {chunk.page_start}-{chunk.page_end} report invoice number "
            f"{seen!r}, but the invoice header says {invoice.invoice_number!r}"
        )
        outcome.conflicts.append(conflict)
        outcome.needs_review = True
        outcome.review_reason = ReviewReason.CHUNK_CONFLICT
        outcome.review_detail = "; ".join(outcome.conflicts)
        log.warning("extract.chunk_conflict", detail=conflict)

    vendor_seen = result.vendor_name_seen
    if vendor_seen and invoice.vendor_name and _norm(vendor_seen) != _norm(invoice.vendor_name):
        # Weaker signal than the number — a continuation page can carry a
        # "remit to" block for a different legal entity — so it is recorded but
        # only forces review when it is the sole conflict indicator.
        conflict = (
            f"pages {chunk.page_start}-{chunk.page_end} name vendor {vendor_seen!r}, "
            f"header says {invoice.vendor_name!r}"
        )
        outcome.conflicts.append(conflict)
        if outcome.review_reason is None:
            outcome.needs_review = True
            outcome.review_reason = ReviewReason.CHUNK_CONFLICT
            outcome.review_detail = "; ".join(outcome.conflicts)


def _norm(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _dedupe(items: list[ExtractedLineItem]) -> None:
    """Drop exact repeats on (page_no, description, amount, quantity).

    Overlapping chunks would otherwise double-count a line, and a double-counted
    line is a subtotal mismatch at best and an overpayment at worst. `line_no` is
    deliberately excluded from the key: it is model-assigned and unreliable
    across concurrent chunks.
    """
    seen: set[tuple[Any, ...]] = set()
    kept: list[ExtractedLineItem] = []
    for item in items:
        key = (
            item.page_no,
            (item.description or "").strip().lower(),
            item.amount,
            item.quantity,
        )
        if key in seen:
            log.info("extract.duplicate_line_dropped", description=(item.description or "")[:40])
            continue
        seen.add(key)
        kept.append(item)
    items[:] = kept


def _renumber(items: list[ExtractedLineItem]) -> None:
    """Assign final line numbers in page order.

    Model-supplied numbers only order lines within one chunk; concurrent chunks
    cannot know what the others found, so the authoritative numbering is applied
    here where the full picture exists.
    """
    items.sort(key=lambda i: (i.page_no if i.page_no is not None else 0, i.line_no))
    for index, item in enumerate(items, start=1):
        item.line_no = index


def _detect_column_headers(chunk: Chunk, by_page: dict[int, PageContent]) -> str | None:
    """Find the line-item table header so continuation pages parse their columns.

    A table split across pages usually prints its header once. Without this the
    model on page 7 sees four unlabelled numeric columns and has to guess which
    is quantity and which is unit price.
    """
    for page in chunk.pages:
        markdown = by_page[page.page_no].markdown
        if not markdown:
            continue
        for match in _TABLE_HEADER_RE.finditer(markdown):
            row = match.group("cells")
            cells = [c.strip() for c in row.split("|") if c.strip()]
            if len(cells) < 2:
                continue
            lowered = " ".join(cells).lower()
            if sum(word in lowered for word in _COLUMN_WORDS) >= 2:
                return " | ".join(cells)[:200]
    return None

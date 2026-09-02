"""Page-atomic chunk planner (PROJECT.md §5).

Three rules, in priority order:

1. **Never exceed the hard cap.** `LLM_MAX_INPUT_TOKENS` (10,000) is a ceiling, not
   a target. Every chunk this planner emits fits inside the content budget.
2. **Chunks are page-atomic.** A chunk is always a set of *whole, contiguous* pages.
   Never 6.5 pages. If a page cannot fit, it is escalated — never split, never
   truncated. Truncation silently drops line items, and a dropped line item is a
   wrong invoice total that reconciles against nothing.
3. **Chunking is conditional.** A 1–3 page invoice fits in one call and gets exactly
   one call. The packing machinery only engages when the budget is actually
   exceeded.

The planner is pure: no I/O, no LLM calls, fully deterministic. That is what makes
it testable, and this is the module that most needs tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from itertools import pairwise

from app.llm.token_budget import content_budget, continuation_budget


class ChunkStrategy(StrEnum):
    SINGLE_CALL = "single_call"
    CHUNKED = "chunked"


@dataclass(frozen=True, slots=True)
class Page:
    """One whole page and what it costs to send."""

    page_no: int
    token_cost: int
    content: str | None = None  # Markdown (agentic OCR path); None on the vision path

    def __post_init__(self) -> None:
        if self.page_no < 1:
            raise ValueError(f"page_no must be >= 1, got {self.page_no}")
        if self.token_cost < 0:
            raise ValueError(f"token_cost must be >= 0, got {self.token_cost}")


@dataclass(frozen=True, slots=True)
class Chunk:
    index: int  # 0-based
    pages: tuple[Page, ...]
    token_cost: int
    budget: int

    @property
    def is_first(self) -> bool:
        return self.index == 0

    @property
    def page_start(self) -> int:
        return self.pages[0].page_no

    @property
    def page_end(self) -> int:
        return self.pages[-1].page_no

    @property
    def page_numbers(self) -> tuple[int, ...]:
        return tuple(p.page_no for p in self.pages)

    @property
    def headroom(self) -> int:
        return self.budget - self.token_cost


@dataclass(slots=True)
class ChunkPlan:
    """The result. `oversized_pages` being non-empty means the caller must escalate
    to Human Review with reason `PAGE_TOO_LARGE` — the plan is not usable as-is."""

    chunks: list[Chunk] = field(default_factory=list)
    strategy: ChunkStrategy = ChunkStrategy.SINGLE_CALL
    oversized_pages: list[int] = field(default_factory=list)
    total_token_cost: int = 0

    @property
    def chunk_count(self) -> int:
        return len(self.chunks)

    @property
    def is_single_call(self) -> bool:
        return self.strategy is ChunkStrategy.SINGLE_CALL

    @property
    def needs_review(self) -> bool:
        return bool(self.oversized_pages)

    def describe(self) -> str:
        if self.needs_review:
            return f"PAGE_TOO_LARGE on page(s) {self.oversized_pages}"
        if self.is_single_call:
            return f"single call, {len(self.chunks[0].pages) if self.chunks else 0} page(s), {self.total_token_cost} tokens"
        ranges = ", ".join(f"p{c.page_start}-{c.page_end}({c.token_cost}t)" for c in self.chunks)
        return f"{self.chunk_count} chunks: {ranges}"


def plan_chunks(
    pages: list[Page],
    *,
    first_budget: int | None = None,
    continuation: int | None = None,
) -> ChunkPlan:
    """Pack whole pages into the fewest chunks that respect the token budget.

    Chunk 1 gets the full content budget. Chunks 2..N get a smaller budget because
    they also carry the continuation context header (vendor, invoice number,
    currency, table column headers) so continuation tables parse correctly.

    Args:
        pages: whole pages in ascending page order. Must be contiguous.
        first_budget: override for chunk 1's budget (defaults to config).
        continuation: override for chunks 2..N (defaults to config).
    """
    first_budget = content_budget() if first_budget is None else first_budget
    continuation = continuation_budget() if continuation is None else continuation

    if continuation > first_budget:
        raise ValueError("continuation budget cannot exceed the first-chunk budget")
    if not pages:
        return ChunkPlan()

    _assert_contiguous_ascending(pages)

    total = sum(p.token_cost for p in pages)

    # ── Rule 3: the common case. Everything fits — one call, no chunking. ──
    if total <= first_budget:
        chunk = Chunk(index=0, pages=tuple(pages), token_cost=total, budget=first_budget)
        return ChunkPlan(
            chunks=[chunk],
            strategy=ChunkStrategy.SINGLE_CALL,
            total_token_cost=total,
        )

    # ── Doesn't fit: greedy-pack contiguous whole pages. ──
    plan = ChunkPlan(strategy=ChunkStrategy.CHUNKED, total_token_cost=total)
    current: list[Page] = []
    current_cost = 0
    chunk_index = 0

    def budget_for(index: int) -> int:
        return first_budget if index == 0 else continuation

    def close_current() -> None:
        nonlocal current, current_cost, chunk_index
        if not current:
            return
        plan.chunks.append(
            Chunk(
                index=chunk_index,
                pages=tuple(current),
                token_cost=current_cost,
                budget=budget_for(chunk_index),
            )
        )
        chunk_index += 1
        current = []
        current_cost = 0

    for page in pages:
        budget = budget_for(chunk_index)

        # A page that cannot fit even in an empty chunk. Splitting it would violate
        # rule 2 and truncating it would violate rule 1's intent, so it escalates.
        # Note the budget only ever shrinks for later chunks, so deferring the page
        # to a fresh chunk cannot rescue it.
        if page.token_cost > budget:
            close_current()
            plan.oversized_pages.append(page.page_no)
            continue

        if current_cost + page.token_cost > budget:
            close_current()
            # Re-check against the *new* chunk's budget: closing chunk 0 moves us to
            # the smaller continuation budget, which the page may no longer fit.
            if page.token_cost > budget_for(chunk_index):
                plan.oversized_pages.append(page.page_no)
                continue

        current.append(page)
        current_cost += page.token_cost

    close_current()

    if len(plan.chunks) == 1 and not plan.oversized_pages:
        plan.strategy = ChunkStrategy.SINGLE_CALL

    _assert_plan_valid(plan, pages)
    return plan


def _assert_contiguous_ascending(pages: list[Page]) -> None:
    for prev, nxt in pairwise(pages):
        if nxt.page_no <= prev.page_no:
            raise ValueError(
                f"pages must be in ascending order; saw {prev.page_no} then {nxt.page_no}"
            )
        if nxt.page_no != prev.page_no + 1:
            raise ValueError(
                f"pages must be contiguous; gap between {prev.page_no} and {nxt.page_no}"
            )


def _assert_plan_valid(plan: ChunkPlan, pages: list[Page]) -> None:
    """Belt-and-braces invariants. A chunker bug corrupts financial data silently,
    so the failure mode should be a loud crash in tests, not a wrong total in QBO."""
    planned = [p.page_no for c in plan.chunks for p in c.pages]
    if sorted(planned) != planned:
        raise AssertionError("chunk pages are not in ascending order")
    if len(set(planned)) != len(planned):
        raise AssertionError("a page was assigned to more than one chunk")

    accounted = set(planned) | set(plan.oversized_pages)
    expected = {p.page_no for p in pages}
    if accounted != expected:
        raise AssertionError(f"pages lost during planning: {sorted(expected - accounted)}")

    for chunk in plan.chunks:
        if chunk.token_cost > chunk.budget:
            raise AssertionError(
                f"chunk {chunk.index} exceeds its budget: {chunk.token_cost} > {chunk.budget}"
            )

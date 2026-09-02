"""Chunker tests (PROJECT.md §5).

The three hard rules are the test plan:
  1. never exceed the token cap
  2. chunks are page-atomic — whole contiguous pages, never a fraction
  3. chunking is conditional — small documents get exactly one call
"""

from __future__ import annotations

import pytest

from app.llm.chunker import ChunkStrategy, Page, plan_chunks

FIRST = 8_000
CONT = 7_700  # first budget minus the continuation context header


def pages(*costs: int) -> list[Page]:
    return [Page(page_no=i, token_cost=c, content=f"page {i}") for i, c in enumerate(costs, 1)]


# ── Rule 3: chunking is conditional ───────────────────────────────────────────
class TestSingleCall:
    @pytest.mark.parametrize("costs", [(500,), (500, 600), (900, 1_100, 800)])
    def test_small_documents_get_exactly_one_call(self, costs: tuple[int, ...]) -> None:
        plan = plan_chunks(pages(*costs), first_budget=FIRST, continuation=CONT)

        assert plan.strategy is ChunkStrategy.SINGLE_CALL
        assert plan.chunk_count == 1
        assert plan.chunks[0].page_numbers == tuple(range(1, len(costs) + 1))

    def test_exactly_at_budget_is_still_one_call(self) -> None:
        plan = plan_chunks(pages(FIRST), first_budget=FIRST, continuation=CONT)
        assert plan.is_single_call

    def test_one_token_over_budget_splits(self) -> None:
        plan = plan_chunks(pages(FIRST, 1), first_budget=FIRST, continuation=CONT)
        assert plan.strategy is ChunkStrategy.CHUNKED
        assert plan.chunk_count == 2

    def test_empty_input(self) -> None:
        plan = plan_chunks([], first_budget=FIRST, continuation=CONT)
        assert plan.chunk_count == 0
        assert not plan.needs_review


# ── Rule 1: never exceed the cap ──────────────────────────────────────────────
class TestBudget:
    def test_no_chunk_ever_exceeds_its_budget(self) -> None:
        plan = plan_chunks(pages(*([1_500] * 40)), first_budget=FIRST, continuation=CONT)

        assert plan.strategy is ChunkStrategy.CHUNKED
        for chunk in plan.chunks:
            assert chunk.token_cost <= chunk.budget

    def test_continuation_chunks_use_the_smaller_budget(self) -> None:
        plan = plan_chunks(pages(*([2_000] * 12)), first_budget=FIRST, continuation=CONT)

        assert plan.chunks[0].budget == FIRST
        assert all(c.budget == CONT for c in plan.chunks[1:])

    def test_continuation_budget_may_not_exceed_first(self) -> None:
        with pytest.raises(ValueError, match="cannot exceed"):
            plan_chunks(pages(100), first_budget=1_000, continuation=2_000)


# ── Rule 2: page-atomic ───────────────────────────────────────────────────────
class TestPageAtomicity:
    def test_every_page_appears_exactly_once(self) -> None:
        costs = [900, 3_100, 2_400, 5_000, 1_200, 4_400, 2_800]
        plan = plan_chunks(pages(*costs), first_budget=FIRST, continuation=CONT)

        assigned = [p.page_no for c in plan.chunks for p in c.pages]
        assert sorted(assigned) == list(range(1, len(costs) + 1))
        assert len(assigned) == len(set(assigned)), "a page was duplicated across chunks"

    def test_pages_within_a_chunk_are_contiguous(self) -> None:
        plan = plan_chunks(pages(*([1_700] * 25)), first_budget=FIRST, continuation=CONT)

        for chunk in plan.chunks:
            nums = chunk.page_numbers
            assert list(nums) == list(range(nums[0], nums[-1] + 1))

    def test_chunks_are_in_ascending_page_order(self) -> None:
        plan = plan_chunks(pages(*([2_600] * 15)), first_budget=FIRST, continuation=CONT)

        ends = [c.page_end for c in plan.chunks]
        starts = [c.page_start for c in plan.chunks]
        assert starts == sorted(starts)
        assert all(starts[i + 1] == ends[i] + 1 for i in range(len(ends) - 1))

    def test_input_must_be_contiguous(self) -> None:
        gapped = [Page(page_no=1, token_cost=10), Page(page_no=3, token_cost=10)]
        with pytest.raises(ValueError, match="contiguous"):
            plan_chunks(gapped, first_budget=FIRST, continuation=CONT)

    def test_input_must_be_ascending(self) -> None:
        reversed_pages = [Page(page_no=2, token_cost=10), Page(page_no=1, token_cost=10)]
        with pytest.raises(ValueError, match="ascending"):
            plan_chunks(reversed_pages, first_budget=FIRST, continuation=CONT)


# ── Oversized pages escalate rather than truncate ─────────────────────────────
class TestOversizedPages:
    def test_page_larger_than_budget_is_flagged_not_split(self) -> None:
        plan = plan_chunks(pages(500, 20_000, 500), first_budget=FIRST, continuation=CONT)

        assert plan.needs_review
        assert plan.oversized_pages == [2]
        # The oversized page is never silently carved up or dropped from accounting.
        assigned = [p.page_no for c in plan.chunks for p in c.pages]
        assert 2 not in assigned
        assert sorted(assigned + plan.oversized_pages) == [1, 2, 3]

    def test_page_that_fits_first_but_not_continuation(self) -> None:
        """A page between the two budgets is only placeable as chunk 1."""
        borderline = (FIRST + CONT) // 2
        plan = plan_chunks(
            pages(FIRST, borderline), first_budget=FIRST, continuation=CONT
        )

        assert plan.oversized_pages == [2]

    def test_all_pages_oversized(self) -> None:
        plan = plan_chunks(pages(50_000, 50_000), first_budget=FIRST, continuation=CONT)

        assert plan.oversized_pages == [1, 2]
        assert plan.chunk_count == 0


# ── Packing quality ───────────────────────────────────────────────────────────
class TestPacking:
    def test_greedy_packing_fills_chunks(self) -> None:
        """4 pages x 2,500 tokens: 3 fit in chunk 1 (7,500 <= 8,000), 1 spills."""
        plan = plan_chunks(pages(2_500, 2_500, 2_500, 2_500), first_budget=FIRST, continuation=CONT)

        assert plan.chunk_count == 2
        assert plan.chunks[0].page_numbers == (1, 2, 3)
        assert plan.chunks[1].page_numbers == (4,)

    def test_total_cost_is_reported(self) -> None:
        plan = plan_chunks(pages(1_000, 2_000, 3_000), first_budget=FIRST, continuation=CONT)
        assert plan.total_token_cost == 6_000

    def test_hundred_page_document(self) -> None:
        """The scenario from the brief: a very long document must still produce a
        valid, complete, in-budget plan."""
        plan = plan_chunks(pages(*([1_000] * 100)), first_budget=FIRST, continuation=CONT)

        assert not plan.needs_review
        assert plan.strategy is ChunkStrategy.CHUNKED
        assert sum(len(c.pages) for c in plan.chunks) == 100
        assert all(c.token_cost <= c.budget for c in plan.chunks)

    def test_zero_cost_pages_do_not_create_empty_chunks(self) -> None:
        plan = plan_chunks(pages(0, 0, 0), first_budget=FIRST, continuation=CONT)
        assert plan.chunk_count == 1


class TestPageValidation:
    def test_rejects_zero_page_number(self) -> None:
        with pytest.raises(ValueError, match="page_no"):
            Page(page_no=0, token_cost=10)

    def test_rejects_negative_cost(self) -> None:
        with pytest.raises(ValueError, match="token_cost"):
            Page(page_no=1, token_cost=-1)

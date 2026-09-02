"""Document classification page-sampling tests (new stage, §3a).

Only `_select_pages` is covered here — it is pure and deterministic. The LLM
call itself (`classify.classify`) is not: mocking `complete_structured` needs
the same respx/circuit-breaker scaffolding as `test_output_truncation.py`, and
that investment was not made for this change. The threshold logic in
`classify()` (`is_invoice = result.is_invoice or confidence < reject_threshold`)
is exercised live instead — see SUMMARY.md.
"""

from __future__ import annotations

from app.parsing.classify import DIRECT_SAMPLE_THRESHOLD, _select_pages
from app.parsing.llamaparse import ParsedPage


def pages(*page_nos: int) -> list[ParsedPage]:
    return [ParsedPage(page_no=n, markdown=f"page {n}", token_count=10) for n in page_nos]


def test_short_document_sent_in_full():
    doc = pages(1, 2, 3)
    assert _select_pages(doc) == doc


def test_exactly_at_threshold_sent_in_full():
    doc = pages(*range(1, DIRECT_SAMPLE_THRESHOLD + 1))
    assert _select_pages(doc) == doc


def test_long_document_samples_first_mid_last():
    doc = pages(*range(1, 21))  # pages 1..20, list index 10 (0-based) is page 11
    sample = _select_pages(doc)
    assert [p.page_no for p in sample] == [1, 11, 20]


def test_sample_stays_in_order_even_with_a_short_middle_gap():
    # 6 pages, one over the threshold: first=1, mid=index 3 -> page 4, last=6.
    doc = pages(*range(1, 7))
    sample = _select_pages(doc)
    assert [p.page_no for p in sample] == [1, 4, 6]


def test_no_duplicate_pages_when_first_equals_mid_or_last():
    # 7 pages is over the threshold; mid (index 3, page 4) is distinct from both
    # ends here, so this exercises the general case rather than a collision —
    # kept as a regression guard for the dedupe path if the threshold changes.
    doc = pages(*range(1, 8))
    sample = _select_pages(doc)
    assert len(sample) == len({p.page_no for p in sample})

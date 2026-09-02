"""Document classification — is this PDF an invoice at all?

Runs after parsing and before segmentation, so a PDF that is not a vendor
invoice (a contract, a resume, a random scan) is stopped before segmentation
and extraction spend anything on it. One cheap structured LLM call, same shape
as segmentation's header adjudication in `segmentation.py`.

**Sampling, not the whole document.** A 100-page invoice batch would otherwise
burn as many tokens on "is this an invoice" as the extraction itself. Invoice
structure (a bill-to, an invoice number, a total) is virtually always visible
on the first or last page of a genuine invoice, so for a document longer than
`DIRECT_SAMPLE_THRESHOLD` pages we send only the first, middle and last page —
enough to see whether invoice structure is present anywhere in the file. A
short document is sent in full: sampling three pages out of four saves nothing
and only adds a chance of missing the one page that mattered.

No temporary PDF is ever built or stored. The per-page text this reuses
(`stages._pages_for_segmentation`) already exists in memory — LlamaParse's
cached Markdown for the agentic-OCR path, PyMuPDF's native text layer for the
vision path — so classification is a text-only call with nothing written to
storage and therefore nothing to clean up afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.enums import LLMPurpose
from app.llm.openrouter import ChatRequest, complete_structured
from app.llm.schemas import DocumentClassification
from app.parsing.llamaparse import ParsedPage

log = get_logger(__name__)

# At or below this many pages, sampling would save little and risks missing the
# one page that actually looks like an invoice — send everything.
DIRECT_SAMPLE_THRESHOLD = 5

# Per-page character budget. This call only needs to spot whether invoice
# vocabulary is present, not read every line — full page bodies belong to
# extraction, not this gate.
PAGE_CHAR_LIMIT = 2_000

_SYSTEM = """\
You are checking whether a document is a vendor invoice — a bill requesting \
payment for goods or services — as opposed to some other kind of PDF someone \
uploaded by mistake: a contract, a resume, a book chapter, a report, an email \
export, and so on.

Look for invoice-defining structure: a billing party and a vendor, an invoice \
number or date, line items or charges, and a total or amount due. A receipt or \
a billing statement showing the same information counts as an invoice — this \
system uses the term loosely.

You may be shown only a sample of pages from a longer document, noted below. \
Judge from what you can see; do not penalise a sample for being incomplete.

If you are genuinely unsure, say so honestly with a lower confidence rather \
than guessing. A wrong "no" discards a real invoice with no way back; a wrong \
"yes" only costs one wasted extraction attempt that later checks will catch.
"""


@dataclass(slots=True)
class ClassificationOutcome:
    is_invoice: bool
    confidence: float
    reason: str
    pages_sampled: list[int]


def _select_pages(pages: list[ParsedPage]) -> list[ParsedPage]:
    """First, middle and last page for a long document; every page otherwise."""
    if len(pages) <= DIRECT_SAMPLE_THRESHOLD:
        return pages

    first, last = pages[0], pages[-1]
    mid = pages[len(pages) // 2]

    seen: set[int] = set()
    sampled: list[ParsedPage] = []
    for page in (first, mid, last):
        if page.page_no not in seen:
            seen.add(page.page_no)
            sampled.append(page)
    return sampled


def _render(pages: list[ParsedPage]) -> str:
    blocks = []
    for page in pages:
        text = (page.markdown or "").strip()[:PAGE_CHAR_LIMIT]
        blocks.append(f"--- PAGE {page.page_no} ---\n{text or '(no extractable text)'}")
    return "\n\n".join(blocks)


async def classify(
    session: AsyncSession,
    pages: list[ParsedPage],
    *,
    document_id: UUID | None = None,
) -> ClassificationOutcome:
    """Decide whether `pages` come from an invoice. Applies the reject threshold
    itself — `is_invoice=False` on the result already means "confident enough to
    stop here", not the model's raw, unthresholded guess (same split as
    `vendor_matcher.match_vendor`'s `is_auto`)."""
    sample = _select_pages(pages)
    sampled_all = len(sample) == len(pages)

    request = ChatRequest(
        messages=[
            {"role": "system", "content": _SYSTEM},
            {
                "role": "user",
                "content": (
                    f"This PDF has {len(pages)} page(s). Shown below: "
                    + (
                        "all of them."
                        if sampled_all
                        else f"a sample — pages {', '.join(str(p.page_no) for p in sample)}."
                    )
                    + f"\n\n{_render(sample)}"
                ),
            },
        ],
        schema_name="document_classification",
        purpose=LLMPurpose.CLASSIFICATION,
        document_id=document_id,
        max_output_tokens=300,
    )

    result, meta = await complete_structured(session, request)
    assert isinstance(result, DocumentClassification)

    is_invoice = result.is_invoice or result.confidence < settings.classify_reject_threshold

    log.info(
        "classify.result",
        document_id=str(document_id) if document_id else None,
        model_verdict=result.is_invoice,
        confidence=round(result.confidence, 2),
        decided=is_invoice,
        model=meta.model,
        pages_sampled=[p.page_no for p in sample],
    )

    return ClassificationOutcome(
        is_invoice=is_invoice,
        confidence=result.confidence,
        reason=result.reason,
        pages_sampled=[p.page_no for p in sample],
    )

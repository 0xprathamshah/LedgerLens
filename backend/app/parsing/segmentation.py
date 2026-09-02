"""Segmentation — split one PDF into N logical invoices (PROJECT.md §5.2a).

A 200-page PDF is almost never one 200-page invoice. It is usually a month of
invoices scanned in one pass. Segmentation and chunking solve *different*
problems and must not be conflated: segmentation decides where one invoice ends
and the next begins; chunking (`app.llm.chunker`) decides how to fit one logical
invoice into a token budget.

The pass is deterministic first and only asks an LLM when it is genuinely unsure.
Four signals drive it, in descending order of trustworthiness:

1. **Invoice-number change** — the strongest signal there is. A page whose
   invoice number differs from the one we are inside starts a new invoice.
2. **`Page 1 of N` reset** — an explicit statement by the document itself that a
   new logical document has begun.
3. **Terminal total** — a `TOTAL DUE` line closes an invoice, so an invoice-ish
   header on the *following* page opens the next one.
4. **Vendor-block change** — weakest on its own (a vendor can bill twice in one
   file), but corroborating when combined with the others.

Where the deterministic pass is confident, we stop. Where it is not, one cheap
LLM call adjudicates using **page headers only** — never full page bodies, which
would blow the token budget on a document we have not even segmented yet. If that
is still inconclusive, the whole document goes to Human Review with a page-range
editor rather than being silently guessed at (`SEGMENTATION_UNCERTAIN`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.enums import LLMPurpose
from app.llm.openrouter import ChatRequest, complete_structured
from app.llm.schemas import SegmentationResult
from app.llm.token_budget import count_text_tokens
from app.parsing.llamaparse import ParsedPage

log = get_logger(__name__)

# How much of a page we inspect for header signals. Invoice metadata lives at the
# top; scanning the whole page just picks up line-item noise.
HEADER_LINES = 18
FOOTER_LINES = 6

# Confidence below which we escalate: first to the LLM, then to a human.
LLM_CONFIRM_THRESHOLD = 0.80
REVIEW_THRESHOLD = 0.55

# The trailing `\b` on the keyword group matters more than it looks: without it,
# `num` matches the first three letters of "Number" and the capture group then
# swallows "ber" as the invoice number. Longest alternatives are listed first for
# the same reason.
_INVOICE_NUMBER_RE = re.compile(
    r"\b(?:invoice|inv|bill|document)\s*(?:numbers?|nos?\.?|nums?\.?|#)\b\s*[:#\-]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9\-_/]{2,31})",
    re.IGNORECASE,
)

# Markdown emphasis and table pipes sit between the label and the value
# (`**Invoice Number**: GBX-77342`), so they are stripped before matching.
_EMPHASIS_RE = re.compile(r"[*_`]{1,3}")
_PAGE_X_OF_Y_RE = re.compile(r"page\s+(\d{1,4})\s*(?:of|/)\s*(\d{1,4})", re.IGNORECASE)
_TOTAL_DUE_RE = re.compile(
    r"\b(?:total\s+due|amount\s+due|balance\s+due|grand\s+total|total\s+amount|total)\b\s*[:.]?\s*"
    r"[$£€₹]?\s*[\d,]+\.?\d*",
    re.IGNORECASE,
)
_INVOICE_HEADER_RE = re.compile(
    r"^\s*#{0,6}\s*(tax\s+)?(invoice|bill|statement|credit\s+note)\b", re.IGNORECASE | re.MULTILINE
)
_MARKDOWN_NOISE_RE = re.compile(r"[#*_`|>\-]+")


@dataclass(frozen=True, slots=True)
class PageSignals:
    """What one page tells us about where it sits in the document."""

    page_no: int
    invoice_number: str | None
    vendor_hint: str | None
    page_index: int | None  # the X in "Page X of Y"
    page_total: int | None  # the Y
    has_invoice_header: bool
    ends_with_total: bool
    header_text: str


@dataclass(frozen=True, slots=True)
class InvoiceSegment:
    page_start: int
    page_end: int
    invoice_number: str | None
    confidence: float
    reason: str

    @property
    def page_numbers(self) -> list[int]:
        return list(range(self.page_start, self.page_end + 1))


@dataclass(slots=True)
class SegmentationOutcome:
    segments: list[InvoiceSegment] = field(default_factory=list)
    confidence: float = 1.0
    method: str = "deterministic"
    needs_review: bool = False
    reason: str = ""

    @property
    def segment_count(self) -> int:
        return len(self.segments)

    def describe(self) -> str:
        ranges = ", ".join(
            f"p{s.page_start}-{s.page_end}({s.invoice_number or '?'})" for s in self.segments
        )
        return f"{self.method}: {self.segment_count} invoice(s) [{ranges}] conf={self.confidence:.2f}"


# ══════════════════════════════════════════════════════════════════════════════
# Signal extraction
# ══════════════════════════════════════════════════════════════════════════════
def extract_signals(page: ParsedPage) -> PageSignals:
    markdown = _EMPHASIS_RE.sub("", page.markdown or "")
    lines = [ln for ln in markdown.splitlines() if ln.strip()]
    header_block = "\n".join(lines[:HEADER_LINES])
    footer_block = "\n".join(lines[-FOOTER_LINES:])

    # LlamaParse gives us real header/footer blocks on many documents; prefer
    # them when present, since they are cleaner than a naive line slice.
    if page.header:
        header_block = f"{_EMPHASIS_RE.sub('', page.header)}\n{header_block}"
    if page.footer:
        footer_block = f"{footer_block}\n{_EMPHASIS_RE.sub('', page.footer)}"

    invoice_number = _find_invoice_number(header_block) or _find_invoice_number(markdown)

    page_match = _PAGE_X_OF_Y_RE.search(header_block) or _PAGE_X_OF_Y_RE.search(footer_block)
    page_index = int(page_match.group(1)) if page_match else None
    page_total = int(page_match.group(2)) if page_match else None

    return PageSignals(
        page_no=page.page_no,
        invoice_number=invoice_number,
        vendor_hint=_vendor_hint(lines),
        page_index=page_index,
        page_total=page_total,
        has_invoice_header=bool(_INVOICE_HEADER_RE.search(header_block)),
        ends_with_total=bool(_TOTAL_DUE_RE.search(footer_block)),
        header_text=header_block[:900],
    )


def _find_invoice_number(text: str) -> str | None:
    """First plausible invoice number in `text`, or None.

    A candidate must contain a digit. Real invoice numbers essentially always do,
    and the requirement cheaply rejects the label words that otherwise get
    captured when a document writes `Invoice No: (see below)`.
    """
    for match in _INVOICE_NUMBER_RE.finditer(text):
        candidate = match.group(1).strip().upper().rstrip(".,;:-")
        if any(c.isdigit() for c in candidate) and len(candidate) >= 3:
            return candidate
    return None


def _vendor_hint(lines: list[str]) -> str | None:
    """First substantial line of the page, stripped of Markdown decoration.

    Invoices lead with the vendor's name in the letterhead; that first line is a
    surprisingly reliable identity signal once the `#` and `**` are gone.
    """
    for line in lines[:6]:
        cleaned = _MARKDOWN_NOISE_RE.sub(" ", line).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if len(cleaned) < 3:
            continue
        # Skip lines that are the word "invoice" and nothing else — that is a
        # document title, not a vendor.
        if _INVOICE_HEADER_RE.match(cleaned) and len(cleaned) < 24:
            continue
        return cleaned[:120].upper()
    return None


# ══════════════════════════════════════════════════════════════════════════════
# Deterministic pass
# ══════════════════════════════════════════════════════════════════════════════
def segment_deterministic(pages: list[ParsedPage]) -> SegmentationOutcome:
    """Boundary detection with no LLM involvement."""
    if not pages:
        return SegmentationOutcome(needs_review=True, confidence=0.0, reason="no pages")

    signals = [extract_signals(p) for p in pages]

    if len(signals) == 1:
        return SegmentationOutcome(
            segments=[
                InvoiceSegment(
                    page_start=signals[0].page_no,
                    page_end=signals[0].page_no,
                    invoice_number=signals[0].invoice_number,
                    confidence=1.0,
                    reason="single-page document",
                )
            ],
            confidence=1.0,
            reason="single page",
        )

    # Decide, for each page after the first, whether it opens a new invoice.
    starts: list[tuple[int, float, str]] = [(0, 1.0, "first page")]
    for i in range(1, len(signals)):
        score, reason = _boundary_score(signals[i - 1], signals[i], signals)
        if score > 0:
            starts.append((i, score, reason))

    segments: list[InvoiceSegment] = []
    for position, (index, score, reason) in enumerate(starts):
        end_index = starts[position + 1][0] - 1 if position + 1 < len(starts) else len(signals) - 1
        number = next(
            (signals[j].invoice_number for j in range(index, end_index + 1) if signals[j].invoice_number),
            None,
        )
        segments.append(
            InvoiceSegment(
                page_start=signals[index].page_no,
                page_end=signals[end_index].page_no,
                invoice_number=number,
                confidence=score,
                reason=reason,
            )
        )

    confidence = _outcome_confidence(segments, signals)
    return SegmentationOutcome(
        segments=segments,
        confidence=confidence,
        method="deterministic",
        needs_review=confidence < REVIEW_THRESHOLD,
        reason=f"{len(segments)} segment(s) from deterministic signals",
    )


def _boundary_score(prev: PageSignals, current: PageSignals, _all: list[PageSignals]) -> tuple[float, str]:
    """Does `current` start a new invoice? Returns (confidence, reason); 0 means no."""

    # 1. Invoice number changed — decisive, and the only signal strong enough to
    #    stand entirely on its own.
    if current.invoice_number and prev.invoice_number:
        if current.invoice_number != prev.invoice_number:
            return 0.97, f"invoice number changed {prev.invoice_number} -> {current.invoice_number}"
        # Same number: explicitly a continuation, whatever else the page looks like.
        return 0.0, ""

    # 2. "Page 1 of N" reset — the document declaring a fresh start. This
    #    function only ever sees pages after the document's first, so a page
    #    calling itself page 1 has genuinely restarted a counter.
    if current.page_index == 1:
        if prev.page_index is not None and prev.page_index >= 1:
            return 0.93, "page counter reset to 1"
        if current.has_invoice_header:
            return 0.90, "page counter reset to 1 with invoice header"

    # 3. Previous page closed with a total and this one opens like an invoice.
    if prev.ends_with_total and current.has_invoice_header:
        if current.invoice_number and current.invoice_number == prev.invoice_number:
            return 0.0, ""
        confidence = 0.88 if current.invoice_number else 0.72
        return confidence, "previous page ended with a total; this page opens a new invoice"

    # 4. Vendor changed *and* this page looks like an invoice header. Vendor
    #    change alone is too weak — a continuation page can repeat a letterhead.
    if (
        current.has_invoice_header
        and current.vendor_hint
        and prev.vendor_hint
        and current.vendor_hint != prev.vendor_hint
    ):
        return 0.70, f"vendor block changed to {current.vendor_hint[:40]!r}"

    # A page that carries a number where the previous page had none, and looks
    # like a header, is a probable start.
    if current.invoice_number and not prev.invoice_number and current.has_invoice_header:
        return 0.75, "invoice header and number appear on a page that follows an unnumbered page"

    return 0.0, ""


def _outcome_confidence(segments: list[InvoiceSegment], signals: list[PageSignals]) -> float:
    """Aggregate confidence for the whole segmentation.

    The weakest boundary sets the ceiling — one shaky split makes the whole
    partition suspect, because a page assigned to the wrong invoice corrupts two
    invoices at once.
    """
    if len(segments) == 1:
        # One invoice spanning the document. Confident unless the pages disagree
        # about which invoice number they carry.
        numbers = {s.invoice_number for s in signals if s.invoice_number}
        if len(numbers) > 1:
            return 0.40
        return 0.95 if numbers else 0.85

    weakest = min(s.confidence for s in segments)

    # Corroboration: if every segment found its own distinct invoice number, the
    # partition is almost certainly right regardless of how it was derived.
    numbers = [s.invoice_number for s in segments]
    if all(numbers) and len(set(numbers)) == len(numbers):
        return max(weakest, 0.94)

    return weakest


# ══════════════════════════════════════════════════════════════════════════════
# LLM adjudication (headers only)
# ══════════════════════════════════════════════════════════════════════════════
_SEGMENTATION_SYSTEM = """\
You are segmenting a PDF that may contain several separate vendor invoices.

You are shown only the HEADER of each page, never the full page. Decide which
contiguous page ranges form one complete invoice.

Rules:
- Every page must belong to exactly one range. Ranges must be contiguous, in
  ascending order, and must cover every page exactly once.
- A continuation page of the same invoice keeps the same invoice number and
  usually has no fresh "INVOICE" title block.
- A new invoice normally shows a new invoice number, a reset page counter, or a
  new vendor letterhead.
- Report confidence honestly. A low score sends the document to a human, which is
  the correct outcome when the headers genuinely do not settle it.
"""


async def segment_with_llm(
    session: AsyncSession,
    pages: list[ParsedPage],
    *,
    document_id: UUID | None = None,
) -> SegmentationOutcome:
    """Adjudicate boundaries with one cheap LLM call over page headers only."""
    signals = [extract_signals(p) for p in pages]
    header_digest = _render_headers(signals)

    request = ChatRequest(
        messages=[
            {"role": "system", "content": _SEGMENTATION_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"This PDF has {len(pages)} pages. Page headers follow.\n\n"
                    f"{header_digest}\n\n"
                    "Return the page ranges, one per logical invoice."
                ),
            },
        ],
        schema_name="segmentation",
        purpose=LLMPurpose.SEGMENTATION,
        document_id=document_id,
        max_output_tokens=1_500,
    )

    result, meta = await complete_structured(session, request)
    assert isinstance(result, SegmentationResult)

    segments, problem = _normalise_boundaries(result, page_count=len(pages), pages=pages)
    if problem:
        log.warning("segmentation.llm_invalid", problem=problem, model=meta.model)
        return SegmentationOutcome(
            segments=segments,
            confidence=0.0,
            method="llm",
            needs_review=True,
            reason=f"LLM returned an unusable partition: {problem}",
        )

    confidence = min((s.confidence for s in segments), default=0.0)
    return SegmentationOutcome(
        segments=segments,
        confidence=confidence,
        method="llm",
        needs_review=confidence < REVIEW_THRESHOLD,
        reason=result.reason[:400],
    )


def _render_headers(signals: list[PageSignals]) -> str:
    """Compact per-page header digest. Deliberately small — this call must stay
    cheap, and full page bodies would defeat the point of segmenting first."""
    blocks: list[str] = []
    for signal in signals:
        facts = []
        if signal.invoice_number:
            facts.append(f"invoice_number={signal.invoice_number}")
        if signal.page_index is not None:
            facts.append(f"page_marker={signal.page_index}/{signal.page_total}")
        if signal.has_invoice_header:
            facts.append("has_invoice_title")
        if signal.ends_with_total:
            facts.append("ends_with_total")
        header = signal.header_text[:400].replace("\n", " | ")
        blocks.append(
            f"--- PAGE {signal.page_no} [{', '.join(facts) or 'no strong signals'}]\n{header}"
        )
    return "\n".join(blocks)


def _normalise_boundaries(
    result: SegmentationResult, *, page_count: int, pages: list[ParsedPage]
) -> tuple[list[InvoiceSegment], str | None]:
    """Force the model's answer to be a real partition, or say why it is not.

    We never trust the model to have produced a valid cover of the page range:
    an overlap silently duplicates line items and a gap silently drops them.
    """
    if not result.boundaries:
        return [], "no boundaries returned"

    ordered = sorted(result.boundaries, key=lambda b: (b.page_start, b.page_end))
    segments: list[InvoiceSegment] = []
    expected_next = pages[0].page_no

    for boundary in ordered:
        if boundary.page_end < boundary.page_start:
            return [], f"inverted range {boundary.page_start}-{boundary.page_end}"
        if boundary.page_start != expected_next:
            return [], (
                f"expected a range starting at page {expected_next}, "
                f"got {boundary.page_start}"
            )
        segments.append(
            InvoiceSegment(
                page_start=boundary.page_start,
                page_end=boundary.page_end,
                invoice_number=boundary.invoice_number,
                confidence=boundary.confidence,
                reason="llm boundary",
            )
        )
        expected_next = boundary.page_end + 1

    last_page = pages[-1].page_no
    if expected_next != last_page + 1:
        return [], f"ranges stop at page {expected_next - 1}, document has {page_count} pages"

    return segments, None


# ══════════════════════════════════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════════════════════════════════
async def segment(
    session: AsyncSession,
    pages: list[ParsedPage],
    *,
    document_id: UUID | None = None,
    allow_llm: bool = True,
) -> SegmentationOutcome:
    """Segment a parsed document into logical invoices.

    Deterministic first; the LLM only adjudicates genuinely ambiguous documents,
    and a still-ambiguous result goes to a human rather than being guessed at.
    """
    outcome = segment_deterministic(pages)

    if outcome.confidence >= LLM_CONFIRM_THRESHOLD or not allow_llm:
        log.info("segmentation.deterministic", result=outcome.describe())
        return outcome

    log.info(
        "segmentation.escalating_to_llm",
        confidence=round(outcome.confidence, 2),
        segments=outcome.segment_count,
    )

    try:
        llm_outcome = await segment_with_llm(session, pages, document_id=document_id)
    except Exception as exc:
        # A segmentation LLM failure must not lose the document. Fall back to the
        # deterministic partition and let a human confirm it.
        log.warning("segmentation.llm_failed", error=str(exc))
        outcome.needs_review = True
        outcome.reason = f"deterministic result, LLM confirmation unavailable ({exc})"
        return outcome

    if llm_outcome.confidence < outcome.confidence:
        # The model was less sure than our own heuristics; keep ours but flag it.
        outcome.needs_review = True
        outcome.reason = "deterministic result retained; LLM was less confident"
        return outcome

    log.info("segmentation.llm", result=llm_outcome.describe())
    return llm_outcome


def estimate_segment_tokens(pages: list[ParsedPage], segment: InvoiceSegment) -> int:
    """Token cost of one segment — feeds the chunking decision (PROJECT.md §5.3)."""
    return sum(
        p.token_count or count_text_tokens(p.markdown)
        for p in pages
        if segment.page_start <= p.page_no <= segment.page_end
    )

"""What a batch will cost, worked out before anyone is billed for it.

The upload preflight shows a figure the user decides on, so the figure has to be
honest about where it came from. Two bases, and the API says which one it used:

* **measured** — actual `llm_call_log` spend divided by actual pages, over the
  last `cost_history_window_days`, for the extraction mode being asked about.
  This is the real number for this account, this Chart of Accounts, and these
  invoice layouts, and it converges after a handful of documents.
* **default** — the configured fallback, used on a fresh install where there is
  no history to measure. Shown as a default in the UI, not dressed up as a
  measurement.

Cost is per **page**, not per file: page count is what drives the token budget
(§3), a ten-page invoice costs roughly ten times a one-page invoice, and the
preflight knows page counts because intake already opened every PDF.

**A known under-report.** `agentic_ocr` pays LlamaParse per page on top of the
model call, and LlamaParse bills in credits that never reach `llm_call_log`. The
measured basis therefore sees only the model half. The configured default carries
both halves, which is why it is so much larger than the vision default — and why
`ESTIMATE_NOTE_AGENTIC` exists to say so on screen rather than quietly showing a
number that is too low.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.enums import ExtractionMode
from app.db.models import Document, LLMCallLog

Basis = Literal["measured", "default"]

# Below this many pages of history the measured figure is noise — one dense
# invoice with sixty line items would set the price for everything after it.
_MIN_PAGES_FOR_MEASURED = 5

ESTIMATE_NOTE_AGENTIC = (
    "Agentic OCR also spends LlamaParse credits, which are billed separately and "
    "are not included in a measured figure."
)


@dataclass(frozen=True, slots=True)
class PageRate:
    """Cost of one page under one extraction mode, and where the number is from."""

    usd_per_page: Decimal
    basis: Basis
    sample_documents: int
    sample_pages: int
    note: str | None = None

    def for_pages(self, pages: int) -> Decimal:
        """Cost of `pages` pages, rounded to the cent-fraction we display.

        Four decimal places, not two: a single page costs less than a cent, and
        rounding an estimate to $0.00 tells the user nothing.
        """
        return (self.usd_per_page * pages).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )


def _configured_rate(mode: ExtractionMode) -> Decimal:
    if mode is ExtractionMode.AGENTIC_OCR:
        return settings.cost_per_page_agentic_ocr_usd
    return settings.cost_per_page_llm_vision_usd


async def page_rate(session: AsyncSession, mode: ExtractionMode) -> PageRate:
    """Cost per page for `mode`, measured where possible.

    The two halves are counted separately on purpose. Joining `llm_call_log` to
    `document` and summing `page_count` would multiply each document's pages by
    the number of calls made against it — a two-page invoice extracted in three
    chunks would report six pages, and the rate would come out a third of its
    real value.
    """
    since = datetime.now(UTC) - timedelta(days=settings.cost_history_window_days)
    note = ESTIMATE_NOTE_AGENTIC if mode is ExtractionMode.AGENTIC_OCR else None

    documents = (
        await session.execute(
            select(
                func.count(Document.id),
                func.coalesce(func.sum(Document.page_count), 0),
            ).where(
                Document.extraction_mode == mode,
                Document.created_at >= since,
                Document.page_count > 0,
            )
        )
    ).one()
    document_count, total_pages = int(documents[0]), int(documents[1])

    if total_pages < _MIN_PAGES_FOR_MEASURED:
        return PageRate(
            usd_per_page=_configured_rate(mode),
            basis="default",
            sample_documents=document_count,
            sample_pages=total_pages,
            note=note,
        )

    spend = (
        await session.execute(
            select(func.coalesce(func.sum(LLMCallLog.cost_usd), 0)).where(
                LLMCallLog.document_id.in_(
                    select(Document.id).where(
                        Document.extraction_mode == mode,
                        Document.created_at >= since,
                        Document.page_count > 0,
                    )
                )
            )
        )
    ).scalar_one()

    total_spend = Decimal(str(spend or 0))
    if total_spend <= 0:
        # Pages exist but nothing was billed against them — every document was a
        # parse-cache hit, or the run never reached extraction. Not a rate.
        return PageRate(
            usd_per_page=_configured_rate(mode),
            basis="default",
            sample_documents=document_count,
            sample_pages=total_pages,
            note=note,
        )

    return PageRate(
        usd_per_page=(total_spend / total_pages).quantize(Decimal("0.000001")),
        basis="measured",
        sample_documents=document_count,
        sample_pages=total_pages,
        note=note,
    )

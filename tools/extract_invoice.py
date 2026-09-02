"""Extract a PDF into strict invoice JSON (PROJECT.md §4, §5).

Runs the real extraction path end to end — segmentation, chunk planning, the
LLM call with the fallback chain and circuit breaker — against a local file,
without going through the queue. This is the tool for checking what the pipeline
would actually see for a given invoice.

    python tools/extract_invoice.py .tmp/samples/acme_invoice.pdf
    python tools/extract_invoice.py invoice.pdf --mode agentic_ocr
    python tools/extract_invoice.py multi.pdf --segment --json

Costs real LLM credits (and LlamaParse credits with `--mode agentic_ocr`).
Use `--plan-only` to see the chunk plan without spending anything.
"""

from __future__ import annotations

import argparse

# `_common` must be imported before anything under `app.` — importing it is what
# puts `backend/` on sys.path. Alphabetical import sorting keeps it first; if it
# ever moves, the very next import fails loudly rather than silently.
from _common import die, emit, field, heading, resolve_path, run
from app.core.config import settings
from app.core.logging import configure_logging
from app.db.enums import ExtractionMode
from app.db.session import session_scope
from app.llm.chunker import plan_chunks
from app.llm.token_budget import content_budget, count_text_tokens
from app.parsing import llamaparse, pdf_utils, segmentation
from app.parsing.llamaparse import ParsedPage
from app.pipeline import extract as extractor


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pdf", help="path to the PDF")
    parser.add_argument(
        "--mode",
        choices=[m.value for m in ExtractionMode],
        default=ExtractionMode.LLM_VISION.value,
        help="extraction mode (default: llm_vision)",
    )
    parser.add_argument(
        "--segment", action="store_true",
        help="segment into logical invoices first, then extract each one",
    )
    parser.add_argument(
        "--plan-only", action="store_true",
        help="show the chunk plan and exit without calling any model",
    )
    parser.add_argument("--pages", help="page range to extract, e.g. 1-3")
    parser.add_argument("--json", action="store_true", help="emit JSON only")
    return parser.parse_args()


def parse_range(value: str | None, page_count: int) -> list[int]:
    if not value:
        return list(range(1, page_count + 1))
    start, _, end = value.partition("-")
    first = int(start)
    last = int(end) if end else first
    return list(range(max(first, 1), min(last, page_count) + 1))


async def load_pages(session, *, data: bytes, sha256: str, filename: str, mode: ExtractionMode):
    """Per-page text for segmentation and chunk-cost estimation."""
    if mode is ExtractionMode.AGENTIC_OCR:
        result = await llamaparse.parse(
            session, sha256=sha256, data=data, filename=filename
        )
        return result.pages

    text_by_page = await pdf_utils.extract_text_by_page(data)
    return [
        ParsedPage(page_no=n, markdown=t, token_count=count_text_tokens(t))
        for n, t in sorted(text_by_page.items())
    ]


async def main() -> int:
    args = parse_args()
    configure_logging()

    path = resolve_path(args.pdf)
    if not path.exists():
        die(f"no such file: {path}")

    mode = ExtractionMode(args.mode)
    data = path.read_bytes()

    if not pdf_utils.looks_like_pdf(data):
        die("that file is not a PDF")

    info = await pdf_utils.inspect(data)
    if info.is_encrypted:
        die("the PDF is password-protected")

    from app.storage import hash_bytes

    _md5, sha256 = hash_bytes(data)

    if not args.json:
        heading(f"{path.name}")
        field("pages", info.page_count)
        field("mode", mode.value)
        field("content budget", f"{content_budget():,} tokens")

    async with session_scope() as session:
        pages = await load_pages(
            session, data=data, sha256=sha256, filename=path.name, mode=mode
        )

        # ── Segmentation ──
        if args.segment:
            outcome = await segmentation.segment(session, pages)
            if not args.json:
                heading("Segmentation")
                field("result", outcome.describe())
                field("needs review", outcome.needs_review)
            segments = [(s.page_start, s.page_end) for s in outcome.segments]
        else:
            wanted = parse_range(args.pages, info.page_count)
            segments = [(wanted[0], wanted[-1])]

        results = []
        for page_start, page_end in segments:
            page_numbers = list(range(page_start, page_end + 1))

            if mode is ExtractionMode.AGENTIC_OCR:
                content = extractor.markdown_pages(pages, page_numbers)
            else:
                content = await extractor.vision_pages(
                    data, page_numbers, model=settings.openrouter_primary_model
                )

            plan = plan_chunks([c.to_page() for c in content])
            if not args.json:
                heading(f"Pages {page_start}-{page_end}")
                field("chunk plan", plan.describe())

            if args.plan_only:
                results.append(
                    {
                        "page_range": [page_start, page_end],
                        "plan": plan.describe(),
                        "chunks": plan.chunk_count,
                        "oversized_pages": plan.oversized_pages,
                    }
                )
                continue

            outcome = await extractor.extract(session, content, mode=mode)
            results.append(
                {
                    "page_range": [page_start, page_end],
                    "model": outcome.model,
                    "chunks": outcome.chunk_count,
                    "prompt_tokens": outcome.prompt_tokens,
                    "completion_tokens": outcome.completion_tokens,
                    "cost_usd": outcome.cost_usd,
                    "needs_review": outcome.needs_review,
                    "conflicts": outcome.conflicts,
                    "invoice": outcome.raw_json,
                }
            )

            if not args.json:
                inv = outcome.invoice
                field("vendor", inv.vendor_name)
                field("invoice number", inv.invoice_number)
                field("invoice date", inv.invoice_date)
                field("currency", inv.currency)
                field("subtotal", inv.subtotal)
                field("tax", inv.tax)
                field("shipping", inv.shipping)
                field("discount", inv.discount)
                field("total", inv.total)
                field("line items", len(inv.line_items))
                field("model", outcome.model)
                field("tokens", f"{outcome.prompt_tokens} in / {outcome.completion_tokens} out")
                field("cost", f"${outcome.cost_usd:.5f}")
                for item in inv.line_items:
                    print(f"      {item.line_no:>2}. {(item.description or '')[:52]:<54} {item.amount}")

    if args.json:
        emit(results)
    return 0


if __name__ == "__main__":
    run(main)

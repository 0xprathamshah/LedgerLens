"""PyMuPDF helpers: inspection, rasterisation, native text extraction.

PyMuPDF is a synchronous C extension. Every entry point here is `async` and
dispatches the real work to a thread — rasterising a 200-page PDF on the event
loop would stall every other request in the process (PROJECT.md §11).

Nothing in this module trusts its input. A PDF is an attacker-controlled file
format with an embedded scripting engine; we sniff magic bytes, refuse encrypted
files, and never execute anything the document asks for.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pymupdf

from app.core.errors import UnsupportedFileError
from app.core.logging import get_logger

log = get_logger(__name__)

PDF_MAGIC = b"%PDF-"

# A page rendered at 150 DPI is ~1275x1650 for US Letter — enough for a vision
# model to read 6pt type, small enough that the image token cost stays sane.
DEFAULT_DPI = 150

# Hard ceiling on rendered pixels per page. A malicious PDF can declare a
# 200x200 inch MediaBox; at 150 DPI that is 900 megapixels of RAM per page.
MAX_RENDER_PIXELS = 40_000_000


@dataclass(frozen=True, slots=True)
class PdfInfo:
    page_count: int
    is_encrypted: bool
    has_embedded_js: bool
    producer: str | None = None
    page_sizes: tuple[tuple[float, float], ...] = ()


def looks_like_pdf(data: bytes) -> bool:
    """Magic-byte sniff (PROJECT.md §10). An extension is a claim, not evidence.

    The header is allowed a small leading offset because some generators emit a
    byte-order mark or stray whitespace before `%PDF-`, and every real reader
    tolerates it.
    """
    return PDF_MAGIC in data[:1024]


def _inspect_sync(data: bytes) -> PdfInfo:
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise UnsupportedFileError(f"Not a readable PDF: {exc}") from exc

    with doc:
        # `needs_pass` means we cannot read the content at all. An owner-password
        # PDF (restricted but readable) opens fine and is allowed through.
        if doc.needs_pass:
            return PdfInfo(page_count=0, is_encrypted=True, has_embedded_js=False)

        # Best-effort and purely informational: we never execute embedded
        # content regardless of what this reports.
        try:
            has_js = bool(doc.is_form_pdf) or doc.embfile_count() > 0
        except Exception:
            has_js = False

        sizes = tuple((p.rect.width, p.rect.height) for p in doc)
        return PdfInfo(
            page_count=doc.page_count,
            is_encrypted=False,
            has_embedded_js=bool(has_js),
            producer=(doc.metadata or {}).get("producer"),
            page_sizes=sizes,
        )


async def inspect(data: bytes) -> PdfInfo:
    """Page count, encryption state and page geometry, without rendering."""
    if not looks_like_pdf(data):
        raise UnsupportedFileError(
            "Sorry — intake only accepts PDF files. This file is not a PDF."
        )
    return await asyncio.to_thread(_inspect_sync, data)


def _render_sync(data: bytes, page_numbers: list[int], dpi: int) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        zoom = dpi / 72.0
        for page_no in page_numbers:
            page = doc[page_no - 1]  # PyMuPDF is 0-indexed; we speak 1-indexed
            rect = page.rect
            scale = zoom
            projected = (rect.width * scale) * (rect.height * scale)
            if projected > MAX_RENDER_PIXELS:
                # Scale down rather than refuse: a very large page is usually a
                # poster-sized scan, and a smaller render still reads.
                scale = zoom * (MAX_RENDER_PIXELS / projected) ** 0.5
                log.warning(
                    "pdf.render_downscaled", page_no=page_no, requested_dpi=dpi,
                    effective_dpi=round(scale * 72, 1),
                )
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
            out[page_no] = pix.tobytes("png")
    return out


async def render_pages(
    data: bytes, page_numbers: list[int], *, dpi: int = DEFAULT_DPI
) -> dict[int, bytes]:
    """Rasterise the given 1-indexed pages to PNG bytes."""
    if not page_numbers:
        return {}
    return await asyncio.to_thread(_render_sync, data, list(page_numbers), dpi)


def _text_sync(data: bytes) -> dict[int, str]:
    out: dict[int, str] = {}
    with pymupdf.open(stream=data, filetype="pdf") as doc:
        for index, page in enumerate(doc, start=1):
            out[index] = page.get_text("text") or ""
    return out


async def extract_text_by_page(data: bytes) -> dict[int, str]:
    """Native text layer, 1-indexed by page.

    Free and instant when the PDF was generated digitally. Used for segmentation
    heuristics and to decide whether a document even needs OCR — a scan returns
    almost nothing here.
    """
    return await asyncio.to_thread(_text_sync, data)


def has_meaningful_text_layer(text_by_page: dict[int, str], *, min_chars_per_page: int = 80) -> bool:
    """True when the PDF carries real extractable text rather than page images.

    Scans and photographed invoices return a handful of stray characters at most.
    The threshold is per-page-average so one text-heavy cover page does not vouch
    for 40 scanned pages behind it.
    """
    if not text_by_page:
        return False
    total = sum(len(t.strip()) for t in text_by_page.values())
    return (total / len(text_by_page)) >= min_chars_per_page


def _split_sync(data: bytes, page_start: int, page_end: int) -> bytes:
    with pymupdf.open(stream=data, filetype="pdf") as src:
        out = pymupdf.open()
        out.insert_pdf(src, from_page=page_start - 1, to_page=page_end - 1)
        blob: bytes = out.tobytes()
        out.close()
    return blob


async def extract_page_range(data: bytes, page_start: int, page_end: int) -> bytes:
    """Carve a page range out into its own PDF — used to give the review UI a
    preview of exactly the pages one logical invoice occupies."""
    return await asyncio.to_thread(_split_sync, data, page_start, page_end)

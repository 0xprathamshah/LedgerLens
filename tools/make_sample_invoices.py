"""Generate sample invoice PDFs for local testing.

These are synthetic but structurally realistic: header block, line-item table,
totals block. Enough to exercise ingest, parse, extraction, segmentation and
validation end to end without needing real vendor invoices (which are
confidential and should never land in the repo).

Usage:
    python tools/make_sample_invoices.py [--out .tmp/samples]

Produces:
    acme_invoice.pdf         single clean invoice, arithmetic consistent
    globex_invoice.pdf       different vendor, different currency
    multi_invoice.pdf        three logical invoices in one PDF (segmentation)
    long_invoice.pdf         60 line items across pages (chunking)
    bad_math_invoice.pdf     totals that do not add up (validation V001/V002)
    not_a_pdf.txt            for intake rejection testing
"""

from __future__ import annotations

import argparse
import sys
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "backend"))

import pymupdf  # noqa: E402

FONT = "helv"
FONT_BOLD = "hebo"
LEFT = 56.0
TOP = 56.0
LINE_HEIGHT = 15.0
PAGE_BOTTOM = 760.0


class Writer:
    """Tiny text layout helper — advances a cursor, breaks pages when full."""

    def __init__(self, doc: pymupdf.Document) -> None:
        self.doc = doc
        self.page = doc.new_page()
        self.y = TOP

    def line(self, text: str = "", *, size: float = 10, bold: bool = False, x: float = LEFT) -> None:
        if self.y > PAGE_BOTTOM:
            self.page = self.doc.new_page()
            self.y = TOP
        if text:
            self.page.insert_text(
                (x, self.y), text, fontsize=size, fontname=FONT_BOLD if bold else FONT
            )
        self.y += max(LINE_HEIGHT, size + 4)

    def new_page(self) -> None:
        self.page = self.doc.new_page()
        self.y = TOP


def money(value: Decimal) -> str:
    return f"{value:,.2f}"


def write_invoice(
    w: Writer,
    *,
    vendor: str,
    address: str,
    number: str,
    invoice_date: str,
    due_date: str,
    currency: str,
    items: list[tuple[str, Decimal, Decimal]],
    tax_rate: Decimal = Decimal("0.085"),
    shipping: Decimal = Decimal("25.00"),
    discount: Decimal = Decimal("0.00"),
    force_total: Decimal | None = None,
    po_number: str | None = None,
) -> None:
    """Render one logical invoice at the writer's current position."""
    w.line(vendor, size=15, bold=True)
    w.line(address, size=9)
    w.line()
    w.line("INVOICE", size=13, bold=True)
    w.line(f"Invoice Number: {number}")
    w.line(f"Invoice Date: {invoice_date}")
    w.line(f"Due Date: {due_date}")
    if po_number:
        w.line(f"PO Number: {po_number}")
    w.line(f"Currency: {currency}")
    w.line()

    w.line(f"{'Description':<44}{'Qty':>6}{'Unit Price':>14}{'Amount':>14}", bold=True)
    w.line("-" * 90, size=8)

    subtotal = Decimal("0.00")
    for description, qty, unit in items:
        amount = (qty * unit).quantize(Decimal("0.01"))
        subtotal += amount
        w.line(f"{description:<44}{qty:>6}{money(unit):>14}{money(amount):>14}")

    tax = (subtotal * tax_rate).quantize(Decimal("0.01"))
    total = force_total if force_total is not None else subtotal + tax + shipping - discount

    w.line("-" * 90, size=8)
    w.line(f"{'Subtotal:':>64}{money(subtotal):>14}")
    w.line(f"{'Tax:':>64}{money(tax):>14}")
    w.line(f"{'Shipping:':>64}{money(shipping):>14}")
    if discount:
        w.line(f"{'Discount:':>64}{money(discount):>14}")
    w.line(f"{'TOTAL DUE:':>64}{money(total):>14}", size=11, bold=True)
    w.line()


ACME_ITEMS = [
    ("Copier paper, 20lb, case of 10 reams", Decimal("12"), Decimal("42.50")),
    ("Toner cartridge, black, high yield", Decimal("4"), Decimal("89.75")),
    ("Desk organiser, mesh, black", Decimal("6"), Decimal("18.00")),
    ("Whiteboard markers, assorted, box of 12", Decimal("8"), Decimal("11.25")),
]

GLOBEX_ITEMS = [
    ("Cloud compute — reserved instances, July", Decimal("1"), Decimal("2450.00")),
    ("Object storage — 4.2 TB-month", Decimal("1"), Decimal("96.60")),
    ("Data egress — 830 GB", Decimal("1"), Decimal("74.70")),
]

INITECH_ITEMS = [
    ("Monthly retainer — IT support", Decimal("1"), Decimal("3200.00")),
    ("On-site visit, after hours", Decimal("3"), Decimal("185.00")),
]


def build_single(out: Path) -> None:
    doc = pymupdf.open()
    write_invoice(
        Writer(doc),
        vendor="ACME OFFICE SUPPLIES LLC",
        address="1200 Industrial Way, Portland OR 97210  ·  billing@acmeoffice.example",
        number="ACME-2026-0417",
        invoice_date="2026-07-14",
        due_date="2026-08-13",
        currency="USD",
        items=ACME_ITEMS,
        discount=Decimal("50.00"),
        po_number="PO-88213",
    )
    doc.save(out / "acme_invoice.pdf")
    doc.close()


def build_globex(out: Path) -> None:
    doc = pymupdf.open()
    write_invoice(
        Writer(doc),
        vendor="GLOBEX CLOUD SERVICES, INC.",
        address="88 Market Street, San Francisco CA 94105",
        number="GBX-77341",
        invoice_date="2026-07-31",
        due_date="2026-08-30",
        currency="USD",
        items=GLOBEX_ITEMS,
        tax_rate=Decimal("0.0"),
        shipping=Decimal("0.00"),
    )
    doc.save(out / "globex_invoice.pdf")
    doc.close()


def build_multi(out: Path) -> None:
    """Three separate invoices concatenated — the segmentation test case."""
    doc = pymupdf.open()
    w = Writer(doc)
    write_invoice(
        w,
        vendor="ACME OFFICE SUPPLIES LLC",
        address="1200 Industrial Way, Portland OR 97210",
        number="ACME-2026-0418",
        invoice_date="2026-07-20",
        due_date="2026-08-19",
        currency="USD",
        items=ACME_ITEMS[:2],
    )
    w.new_page()
    write_invoice(
        w,
        vendor="GLOBEX CLOUD SERVICES, INC.",
        address="88 Market Street, San Francisco CA 94105",
        number="GBX-77342",
        invoice_date="2026-07-31",
        due_date="2026-08-30",
        currency="USD",
        items=GLOBEX_ITEMS,
        tax_rate=Decimal("0.0"),
        shipping=Decimal("0.00"),
    )
    w.new_page()
    write_invoice(
        w,
        vendor="INITECH SYSTEMS LTD",
        address="4 Kingsway, Leeds LS1 2AB, United Kingdom",
        number="INI-5590",
        invoice_date="2026-08-01",
        due_date="2026-09-01",
        currency="GBP",
        items=INITECH_ITEMS,
        tax_rate=Decimal("0.20"),
        shipping=Decimal("0.00"),
    )
    doc.save(out / "multi_invoice.pdf")
    doc.close()


def build_long(out: Path) -> None:
    """A single invoice with a long line-item table — the chunking test case."""
    items = [
        (f"Part {i:03d} — replacement widget assembly, revision {chr(65 + i % 26)}",
         Decimal(str(1 + i % 9)),
         Decimal(str(round(12.5 + i * 3.17, 2))))
        for i in range(60)
    ]
    doc = pymupdf.open()
    write_invoice(
        Writer(doc),
        vendor="WIDGET DYNAMICS CORP",
        address="7700 Foundry Road, Cleveland OH 44115",
        number="WD-2026-11207",
        invoice_date="2026-06-30",
        due_date="2026-07-30",
        currency="USD",
        items=items,
        shipping=Decimal("310.00"),
    )
    doc.save(out / "long_invoice.pdf")
    doc.close()


def build_bad_math(out: Path) -> None:
    """Totals deliberately inconsistent — exercises V001/V002."""
    doc = pymupdf.open()
    write_invoice(
        Writer(doc),
        vendor="ACME OFFICE SUPPLIES LLC",
        address="1200 Industrial Way, Portland OR 97210",
        number="ACME-2026-0419",
        invoice_date="2026-07-22",
        due_date="2026-08-21",
        currency="USD",
        items=ACME_ITEMS[:3],
        force_total=Decimal("9999.99"),
    )
    doc.save(out / "bad_math_invoice.pdf")
    doc.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=".tmp/samples", help="output directory")
    args = parser.parse_args()

    out = Path(args.out)
    if not out.is_absolute():
        out = REPO_ROOT / out
    out.mkdir(parents=True, exist_ok=True)

    build_single(out)
    build_globex(out)
    build_multi(out)
    build_long(out)
    build_bad_math(out)
    (out / "not_a_pdf.txt").write_text(
        "This is not a PDF. Intake must reject it by magic bytes, not extension.\n",
        encoding="utf-8",
    )

    for path in sorted(out.iterdir()):
        if path.suffix == ".pdf":
            with pymupdf.open(path) as doc:
                pages = f"{doc.page_count} page(s)"
        else:
            pages = "not a PDF"
        print(f"  {path.name:<26} {path.stat().st_size:>8,} bytes  {pages}")
    print(f"\nWrote samples to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Content-duplicate detection (PROJECT.md §8, rule V007).

The scenario these guard, in full: `01_aws_cloud_hosting.pdf` is uploaded and
pushed to QuickBooks. Later, `02_aws_cloud_hosting_DUPLICATE.pdf` — the same bill
re-exported, so a *different* sha256 — is uploaded in a batch of three. The
file-hash gate at ingest cannot see it, and correctly does not fire. The only
evidence available is what the extractor read off the page: same vendor, same
invoice number.

Before this module existed, the pipeline discovered that fact by writing
`vendor_id` and having Postgres refuse it. The `match_vendor` job retried five
times, dead-lettered, and left the invoice with no vendor at all; every later
edit hit the same constraint and returned a 500 the browser could not read.
"""

from __future__ import annotations

import pytest

from app.db.enums import ReviewReason
from app.pipeline.duplicates import normalise_number


class TestNormaliseNumber:
    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("INV-10456", "inv10456"),
            ("AWS-2026-887341", "aws 2026 887341"),
            ("CPL/0826/77410", "CPL-0826-77410"),
            ("  AL-10456  ", "al10456"),
        ],
    )
    def test_formatting_differences_are_the_same_number(self, left, right):
        """Separators and case are how a number was typed, not which one it is."""
        assert normalise_number(left) == normalise_number(right)

    @pytest.mark.parametrize(
        ("left", "right"),
        [
            ("INV-10456", "INV-10457"),
            ("AWS-2026-887341", "AWS-2025-887341"),
            ("INV-1", "INV-10"),
        ],
    )
    def test_different_numbers_stay_different(self, left, right):
        assert normalise_number(left) != normalise_number(right)

    @pytest.mark.parametrize("value", [None, "", "   ", "---"])
    def test_nothing_normalises_to_nothing(self, value):
        """An empty key must never match another empty key and claim a duplicate."""
        assert normalise_number(value) == ""


def test_duplicate_invoice_is_a_review_reason():
    """A duplicate is escalated to a human, not failed and not retried.

    The column is VARCHAR(48) with no CHECK constraint, so this value needs no
    migration — but the frontend switches on it, so it does need to be stable.
    """
    assert ReviewReason.DUPLICATE_INVOICE == "duplicate_invoice"


def test_frontend_knows_every_review_reason():
    """The union in `lib/api.ts` mirrors this enum; drift makes a reason unlabelled."""
    from pathlib import Path

    source = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "api.ts"
    text = source.read_text(encoding="utf-8")

    missing = [r.value for r in ReviewReason if f'"{r.value}"' not in text]
    assert not missing, f"frontend ReviewReason union is missing: {missing}"

"""The upload review dialog's contract (SUMMARY §13).

The dialog exists so nobody spends money by surprise, which puts three
requirements on the code behind it:

* what it promises is what the ingest then does — same intake, same dedupe rule;
* it commits nothing, so opening and cancelling it is free;
* a file staged for review cannot be pulled into somebody else's batch.

These cover the parts that need no database. The two queries that do —
`preflight.analyse()` and `cost_estimate.page_rate()` — are exercised by running
the app, not here.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.api.routes.batches import _staged_refs
from app.core.errors import ValidationError
from app.db.enums import DocumentStatus, ExtractionMode
from app.pipeline.cost_estimate import PageRate, _configured_rate
from app.pipeline.ingest import REPROCESSABLE
from app.pipeline.preflight import PreflightFile, PreflightReport, staging_key

SHA = "4fe11a6f402a" + "0" * 52
OTHER_SHA = "4ada8dfc723e" + "0" * 52


class TestStagingKey:
    def test_scoped_to_the_owner(self) -> None:
        """The proceed request names files by hash alone. Without the user in the
        key, knowing a hash would be enough to ingest someone else's upload."""
        mine = staging_key("user-a", SHA)
        theirs = staging_key("user-b", SHA)
        assert mine != theirs
        assert mine.startswith("staging/")

    @pytest.mark.parametrize(
        "user_id",
        ["../../etc/passwd", "a/b/c", "with spaces", "semi;colon", "%2e%2e"],
    )
    def test_never_escapes_the_prefix(self, user_id: str) -> None:
        """The id comes from a JWT claim — treated as hostile, like any input
        that reaches a storage key."""
        key = staging_key(user_id, SHA)
        assert key.startswith("staging/")
        assert key.count("/") == 2, key
        assert ".." not in key

    def test_empty_id_still_produces_a_key(self) -> None:
        assert staging_key("", SHA) == f"staging/anonymous/{SHA}"


class TestStagedRefs:
    def test_accepts_bare_hashes(self) -> None:
        refs = _staged_refs(f'["{SHA}"]')
        assert [r.sha256 for r in refs] == [SHA]

    def test_carries_the_filename(self) -> None:
        """Staging is content-addressed, so the name is the one thing it cannot
        recover — without it a document would be filed under its own hash."""
        refs = _staged_refs(f'[{{"sha256": "{SHA}", "filename": "acme.pdf"}}]')
        assert refs[0].filename == "acme.pdf"

    def test_falls_back_to_a_name_when_none_was_sent(self) -> None:
        assert _staged_refs(f'["{SHA}"]')[0].filename.endswith(".pdf")

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            "{}",
            "[]",
            '["../../etc/passwd"]',
            '["short"]',
            '[123]',
            '[{"sha256": null}]',
            f'["{SHA.upper()}"]',  # hex is lowercase; uppercase is a different key
        ],
    )
    def test_refuses_anything_that_is_not_a_sha256(self, raw: str) -> None:
        with pytest.raises(ValidationError):
            _staged_refs(raw)


class TestPageRate:
    def test_sub_cent_estimates_keep_their_precision(self) -> None:
        """One page costs less than a cent. Rounding to two places would show
        $0.00 and tell the reader nothing."""
        rate = PageRate(Decimal("0.0045"), "measured", 10, 12)
        assert rate.for_pages(1) == Decimal("0.0045")

    def test_scales_with_pages(self) -> None:
        rate = PageRate(Decimal("0.0045"), "measured", 10, 12)
        assert rate.for_pages(10) == Decimal("0.0450")

    def test_zero_pages_is_free(self) -> None:
        assert PageRate(Decimal("0.0045"), "default", 0, 0).for_pages(0) == Decimal("0")

    def test_agentic_ocr_is_dearer_than_vision(self) -> None:
        """It pays LlamaParse per page on top of the model call."""
        assert _configured_rate(ExtractionMode.AGENTIC_OCR) > _configured_rate(
            ExtractionMode.LLM_VISION
        )


def _file(verdict: str, *, pages: int = 1, cost: str | None = None) -> PreflightFile:
    return PreflightFile(
        id=f"{verdict}-{pages}-{cost}",
        filename="x.pdf",
        verdict=verdict,  # type: ignore[arg-type]
        byte_size=1024,
        sha256=SHA if verdict != "rejected" else None,
        page_count=pages,
        estimated_cost_usd=Decimal(cost) if cost else None,
    )


class TestReportTotals:
    def _report(self) -> PreflightReport:
        report = PreflightReport(
            extraction_mode=ExtractionMode.LLM_VISION,
            rate=PageRate(Decimal("0.0045"), "measured", 10, 12),
        )
        report.files = [
            _file("ready", pages=2, cost="0.0090"),
            _file("ready", pages=3, cost="0.0135"),
            _file("duplicate", pages=9),
            _file("rejected", pages=0),
        ]
        return report

    def test_only_ready_files_are_costed(self) -> None:
        """A skipped file is never sent, so it must never appear in the price."""
        report = self._report()
        assert report.total_pages == 5
        assert report.estimated_cost_usd == Decimal("0.0225")

    def test_totals_account_for_every_file(self) -> None:
        totals = self._report().as_dict()["totals"]
        assert totals["files"] == 4
        assert totals["ready"] + totals["duplicates"] + totals["rejected"] == 4

    def test_proceed_sends_only_ready_hashes(self) -> None:
        """The dialog offers no override. A duplicate forced through is a vendor
        paid twice, which is the thing this screen exists to prevent."""
        payload = self._report().as_dict()
        assert len(payload["staged_sha256"]) == 2
        assert payload["can_proceed"] is True

    def test_cannot_proceed_with_nothing_ready(self) -> None:
        report = PreflightReport(
            extraction_mode=ExtractionMode.LLM_VISION,
            rate=PageRate(Decimal("0.0045"), "default", 0, 0),
        )
        report.files = [_file("rejected"), _file("duplicate")]
        payload = report.as_dict()
        assert payload["can_proceed"] is False
        assert payload["staged_sha256"] == []


class TestPreviewability:
    def test_a_staged_pdf_can_be_opened(self) -> None:
        assert _file("ready").previewable
        assert _file("duplicate").previewable

    def test_a_rejected_file_cannot(self) -> None:
        """Its bytes were never kept — a PNG is not a PDF to preview."""
        assert not _file("rejected").previewable


def test_preflight_and_ingest_share_one_reprocessable_rule() -> None:
    """The dialog's verdict must be the ingest's verdict.

    `preflight` imports this set from `ingest` rather than restating it; a second
    copy would drift and the dialog would promise an outcome the ingest then
    contradicts.
    """
    assert {DocumentStatus.FAILED, DocumentStatus.DUPLICATE} == REPROCESSABLE

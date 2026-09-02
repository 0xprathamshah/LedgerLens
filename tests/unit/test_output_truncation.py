"""Output-truncation path (SUMMARY.md §8).

The bug this guards against is quiet and expensive: the model hits `max_tokens`
mid-JSON, the reply is a valid *prefix* of the right answer, and every line item
after the cut is simply gone. Accepting that produces an invoice whose total
reconciles against nothing.

Three behaviours are load-bearing and each is tested here:

1. Truncation is detected from `finish_reason` and raised as its own error — not
   as a schema violation, because the repair ladder and the fallback model both
   face the identical output ceiling and would just burn money.
2. It never counts against the circuit breaker. The provider is healthy; we
   asked for too much.
3. The caller responds by asking for *less* — re-planning with a smaller
   per-chunk input budget — and escalates to review only when there is nothing
   left to shrink.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest
import respx

from app.core.config import settings
from app.core.errors import OutputTruncatedError, SchemaViolationError
from app.db.enums import CircuitState, ExtractionMode, LLMPurpose, ReviewReason
from app.llm import circuit_breaker as cb
from app.llm import openrouter
from app.llm.openrouter import CallMeta, ChatRequest, _hit_output_limit, complete_structured
from app.pipeline import extract as extractor

# ══════════════════════════════════════════════════════════════════════════════
# Fixtures / stubs
# ══════════════════════════════════════════════════════════════════════════════
GOOD_JSON = (
    '{"vendor_name":"Acme","invoice_number":"A-1","invoice_date":"2026-01-01",'
    '"due_date":null,"currency":"USD","subtotal":"10.00","tax":"0.00",'
    '"shipping":null,"discount":null,"total":"10.00","po_number":null,'
    '"memo":null,"line_items":[{"page_no":1,"line_no":1,"description":"Widget",'
    '"quantity":"1","unit_price":"10.00","amount":"10.00"}]}'
)


class FakeSession:
    """Just enough AsyncSession for the client's bookkeeping calls."""

    def __init__(self) -> None:
        self.added: list[Any] = []
        self.commits = 0

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1


def completion(content: str, *, finish_reason: str = "stop", **extra: Any) -> dict[str, Any]:
    choice: dict[str, Any] = {
        "index": 0,
        "message": {"role": "assistant", "content": content},
        "finish_reason": finish_reason,
    }
    choice.update(extra)
    return {
        "id": "gen-test",
        "choices": [choice],
        "usage": {"prompt_tokens": 1_000, "completion_tokens": 12_000, "cost": 0.004},
    }


@pytest.fixture
def breaker_stub(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Neutralise the Postgres-backed breaker and record what it was told."""
    calls: dict[str, list[str]] = {"success": [], "failure": []}

    async def fake_check(_session: Any, model: str) -> cb.Decision:
        return cb.Decision(allowed=True, state=CircuitState.CLOSED)

    async def fake_success(_session: Any, model: str) -> None:
        calls["success"].append(model)

    async def fake_failure(_session: Any, model: str, *, error: str) -> None:
        calls["failure"].append(model)

    monkeypatch.setattr(cb, "check", fake_check)
    monkeypatch.setattr(cb, "record_success", fake_success)
    monkeypatch.setattr(cb, "record_failure", fake_failure)
    return calls


@pytest.fixture
def no_call_log(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture `llm_call_log` writes without a database."""
    rows: list[dict[str, Any]] = []

    async def fake_log(
        _session: Any,
        _request: ChatRequest,
        meta: CallMeta,
        *,
        success: bool,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        rows.append({"model": meta.model, "success": success, "error_code": error_code})

    monkeypatch.setattr(openrouter, "_log_call", fake_log)
    return rows


@pytest.fixture(autouse=True)
async def _reset_client(monkeypatch: pytest.MonkeyPatch):
    """Force a fresh httpx client per test so respx sees every request."""
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    await openrouter.close_client()
    yield
    await openrouter.close_client()


def extraction_request() -> ChatRequest:
    return ChatRequest(
        messages=[{"role": "user", "content": "extract"}],
        schema_name="extracted_invoice",
        purpose=LLMPurpose.EXTRACTION,
    )


# ══════════════════════════════════════════════════════════════════════════════
# 1. Detection
# ══════════════════════════════════════════════════════════════════════════════
class TestHitOutputLimit:
    @pytest.mark.parametrize(
        "payload",
        [
            {"choices": [{"finish_reason": "length"}]},
            {"choices": [{"finish_reason": "LENGTH"}]},
            {"choices": [{"finish_reason": "stop", "native_finish_reason": "MAX_TOKENS"}]},
            {"choices": [{"finish_reason": "max_tokens"}]},
        ],
    )
    def test_recognises_every_provider_spelling(self, payload: dict[str, Any]) -> None:
        assert _hit_output_limit(payload) is True

    @pytest.mark.parametrize(
        "payload",
        [
            {"choices": [{"finish_reason": "stop"}]},
            {"choices": [{"finish_reason": "tool_calls"}]},
            {"choices": [{}]},
            {"choices": []},
            {},
            {"choices": ["not-a-dict"]},
        ],
    )
    def test_normal_completions_are_not_truncation(self, payload: dict[str, Any]) -> None:
        assert _hit_output_limit(payload) is False

    def test_content_filter_is_not_truncation(self) -> None:
        # A refusal routes to review; it must not be mistaken for a budget
        # problem, because shrinking the chunk would not change the answer.
        assert _hit_output_limit({"choices": [{"finish_reason": "content_filter"}]}) is False


# ══════════════════════════════════════════════════════════════════════════════
# 2. The client refuses to repair, fall back, or blame the provider
# ══════════════════════════════════════════════════════════════════════════════
@respx.mock
async def test_truncation_raises_immediately_without_repair_or_fallback(
    breaker_stub: dict[str, list[str]], no_call_log: list[dict[str, Any]]
) -> None:
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(
            200, json=completion('{"vendor_name":"Acme","line_ite', finish_reason="length")
        )
    )

    with pytest.raises(OutputTruncatedError) as exc_info:
        await complete_structured(FakeSession(), extraction_request())

    # Exactly one HTTP call: no repair attempt, no fallback model, no retry.
    # Each of those would hit the same `max_tokens` ceiling and cost real money.
    assert route.call_count == 1
    assert exc_info.value.details["max_output_tokens"] == settings.llm_max_output_tokens
    assert no_call_log == [
        {"model": settings.openrouter_primary_model, "success": False, "error_code": "output_truncated"}
    ]


@respx.mock
async def test_truncation_never_trips_the_breaker(
    breaker_stub: dict[str, list[str]], no_call_log: list[dict[str, Any]]
) -> None:
    respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=completion("{", finish_reason="length"))
    )

    with pytest.raises(OutputTruncatedError):
        await complete_structured(FakeSession(), extraction_request())

    # The provider answered a 200 in good health. Counting this as a failure
    # would open the breaker for every other invoice in the batch.
    assert breaker_stub["failure"] == []
    assert breaker_stub["success"] == []


@respx.mock
async def test_genuine_schema_violation_still_repairs_and_trips(
    breaker_stub: dict[str, list[str]], no_call_log: list[dict[str, Any]]
) -> None:
    """Guard the other side of the split: `finish_reason: stop` behaves as before."""
    route = respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=completion("{not json", finish_reason="stop"))
    )

    with pytest.raises(SchemaViolationError):
        await complete_structured(FakeSession(), extraction_request())

    # Two models x (1 attempt + 1 repair) — the ladder is untouched.
    assert route.call_count == 4
    assert breaker_stub["failure"] == [
        settings.openrouter_primary_model,
        settings.openrouter_fallback_model,
    ]


@respx.mock
async def test_valid_output_is_unaffected(
    breaker_stub: dict[str, list[str]], no_call_log: list[dict[str, Any]]
) -> None:
    respx.post("https://openrouter.ai/api/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=completion(GOOD_JSON))
    )

    result, meta = await complete_structured(FakeSession(), extraction_request())

    assert result.invoice_number == "A-1"
    assert meta.repaired is False
    assert breaker_stub["success"] == [settings.openrouter_primary_model]


# ══════════════════════════════════════════════════════════════════════════════
# 3. The re-plan ladder
# ══════════════════════════════════════════════════════════════════════════════
class TestShrinkBudgets:
    def test_halves_until_it_reaches_the_floor(self) -> None:
        rung = extractor._shrink_budgets(8_000, 7_700, floor=1_000)
        assert rung is not None
        first, cont = rung
        assert first == 4_000
        assert cont == 3_700

    def test_never_goes_below_the_floor(self) -> None:
        # A budget below the largest page would turn truncation into a spurious
        # PAGE_TOO_LARGE, which reports the wrong thing to the reviewer.
        rung = extractor._shrink_budgets(1_200, 900, floor=1_000)
        assert rung is not None
        assert rung[0] == 1_000

    def test_returns_none_once_a_chunk_is_one_page(self) -> None:
        assert extractor._shrink_budgets(1_000, 1_000, floor=1_000) is None
        assert extractor._shrink_budgets(900, 900, floor=1_000) is None

    def test_continuation_never_exceeds_the_first_budget(self) -> None:
        # `plan_chunks` rejects that combination outright, so the ladder must
        # never hand it one.
        rung = extractor._shrink_budgets(600, 600, floor=100)
        assert rung is not None
        assert rung[1] <= rung[0]


class _StubMeta:
    model = "stub/model"
    prompt_tokens = 100
    completion_tokens = 200
    cost_usd = Decimal("0.001")


def _pages(count: int, cost: int) -> list[extractor.PageContent]:
    return [
        extractor.PageContent(page_no=i, token_cost=cost, markdown=f"page {i} body")
        for i in range(1, count + 1)
    ]


@pytest.fixture
def budget_knobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Small, explicit budgets so the ladder's arithmetic is readable in the test."""
    monkeypatch.setattr(extractor, "content_budget", lambda: 4_000)
    monkeypatch.setattr(extractor, "continuation_budget", lambda: 3_700)


async def test_extract_replans_with_a_smaller_budget_and_succeeds(
    monkeypatch: pytest.MonkeyPatch, budget_knobs: None
) -> None:
    """Truncation on the first plan; the shrunken plan goes through."""
    plans: list[int] = []

    async def fake_run_plan(_session, plan, _by_page, **kwargs):
        plans.append(plan.chunk_count)
        kwargs["usage"].absorb(_StubMeta())
        if len(plans) == 1:
            raise OutputTruncatedError("too many line items", details={"model": "stub/model"})
        return extractor.ExtractionOutcome(
            invoice=extractor.ExtractedInvoice(),
            mode=ExtractionMode.AGENTIC_OCR,
            model="stub/model",
            chunk_count=plan.chunk_count,
        )

    monkeypatch.setattr(extractor, "_run_plan", fake_run_plan)

    outcome = await extract_pages(_pages(4, 900))

    # 4x900 fits a 4,000 budget in one call. Halved to 2,000/1,700 it packs as
    # p1-2 (1,800), p3 (900), p4 (900) — the continuation budget is tighter than
    # the first chunk's, so the tail does not pair up.
    assert plans == [1, 3]
    assert outcome.needs_review is False
    # Both attempts are billed to this invoice — the truncated one cost real money.
    assert outcome.cost_usd == Decimal("0.002")


async def test_extract_escalates_when_there_is_nothing_left_to_shrink(
    monkeypatch: pytest.MonkeyPatch, budget_knobs: None
) -> None:
    attempts: list[int] = []

    async def always_truncates(_session, plan, _by_page, **kwargs):
        attempts.append(plan.chunk_count)
        kwargs["usage"].absorb(_StubMeta())
        raise OutputTruncatedError("still too long", details={"model": "stub/model"})

    monkeypatch.setattr(extractor, "_run_plan", always_truncates)

    outcome = await extract_pages(_pages(4, 900))

    assert outcome.needs_review is True
    assert outcome.review_reason is ReviewReason.EXTRACTION_TRUNCATED
    assert "not accepted" in outcome.review_detail
    # No partial invoice is ever handed downstream: an incomplete line-item list
    # is exactly the wrong total this whole path exists to prevent.
    assert outcome.invoice.line_items == []
    assert outcome.invoice.total is None
    assert len(attempts) == settings.llm_truncation_replan_attempts + 1


async def test_single_page_invoice_escalates_on_the_first_truncation(
    monkeypatch: pytest.MonkeyPatch, budget_knobs: None
) -> None:
    """One page is the finest granularity there is — re-planning cannot help."""
    attempts: list[int] = []

    async def always_truncates(_session, plan, _by_page, **kwargs):
        attempts.append(plan.chunk_count)
        raise OutputTruncatedError("60 line items on one page", details={"model": "stub/model"})

    monkeypatch.setattr(extractor, "_run_plan", always_truncates)

    outcome = await extract_pages(_pages(1, 3_900))

    assert attempts == [1]  # not retried: there is no smaller ask
    assert outcome.review_reason is ReviewReason.EXTRACTION_TRUNCATED


async def test_other_failures_still_propagate(
    monkeypatch: pytest.MonkeyPatch, budget_knobs: None
) -> None:
    """Only truncation is re-planned. Everything else is still a real failure."""

    async def boom(_session, _plan, _by_page, **_kwargs):
        raise SchemaViolationError("model returned prose")

    monkeypatch.setattr(extractor, "_run_plan", boom)

    with pytest.raises(SchemaViolationError):
        await extract_pages(_pages(2, 900))


async def extract_pages(pages: list[extractor.PageContent]):
    return await extractor.extract(
        FakeSession(),  # type: ignore[arg-type]
        pages,
        mode=ExtractionMode.AGENTIC_OCR,
    )

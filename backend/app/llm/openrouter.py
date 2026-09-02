"""OpenRouter client with a breaker-guarded fallback chain (PROJECT.md §4).

Call path for one logical request:

    primary model ──▶ breaker CLOSED? ──▶ up to N attempts w/ backoff
         │                  │                      │
         │                  └─ OPEN ───────┐       ├─ schema violation ─▶ 1 repair call
         ▼                                 ▼       ▼
    fallback model ──▶ breaker CLOSED? ──▶ same ladder
         │
         └─ both exhausted ──▶ CircuitOpenError (retryable: the job re-queues,
                                it does NOT fail — a provider outage must not
                                dead-letter a batch of invoices)

`temperature=0` is non-negotiable and asserted at config load.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import (
    CircuitOpenError,
    OutputTruncatedError,
    PermanentError,
    SchemaViolationError,
)
from app.core.logging import get_logger
from app.db.enums import LLMPurpose
from app.db.models import LLMCallLog
from app.llm import circuit_breaker as cb
from app.llm.schemas import SCHEMA_REGISTRY, response_format_for
from app.llm.token_budget import vision_calibrator

log = get_logger(__name__)

_client: httpx.AsyncClient | None = None
_semaphore: asyncio.Semaphore | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        settings.require("openrouter_api_key")
        _client = httpx.AsyncClient(
            base_url=settings.openrouter_base_url,
            timeout=httpx.Timeout(settings.openrouter_timeout_seconds, connect=10.0),
            headers={
                "Authorization": f"Bearer {settings.openrouter_api_key}",
                "Content-Type": "application/json",
                # OpenRouter attribution headers — no user data.
                "HTTP-Referer": "https://github.com/ledgerlens",
                "X-Title": "LedgerLens",
            },
            limits=httpx.Limits(max_connections=settings.openrouter_max_concurrency * 2),
        )
    return _client


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(settings.openrouter_max_concurrency)
    return _semaphore


async def close_client() -> None:
    global _client, _semaphore
    if _client is not None:
        await _client.aclose()
    _client = None
    _semaphore = None


@dataclass(slots=True)
class CallMeta:
    model: str
    is_fallback: bool
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_usd: Decimal | None = None
    latency_ms: int = 0
    attempts: int = 1
    repaired: bool = False
    circuit_state: str = "closed"


@dataclass(slots=True)
class _Attempt:
    """Outcome of one HTTP round trip."""

    ok: bool
    payload: dict[str, Any] | None = None
    status_code: int | None = None
    error: str = ""
    exc: BaseException | None = None
    retry_after: float | None = None
    latency_ms: int = 0
    trip_worthy: bool = False
    permanent: bool = False


@dataclass(slots=True)
class ChatRequest:
    messages: list[dict[str, Any]]
    schema_name: str
    purpose: LLMPurpose
    invoice_id: UUID | None = None
    document_id: UUID | None = None
    chunk_index: int | None = None
    chunk_total: int | None = None
    image_count: int = 0
    max_output_tokens: int | None = None
    extra_body: dict[str, Any] = field(default_factory=dict)


async def complete_structured(
    session: AsyncSession,
    request: ChatRequest,
) -> tuple[BaseModel, CallMeta]:
    """Run `request` against the fallback chain and return validated output.

    Raises:
        CircuitOpenError: every model is unavailable — caller should re-queue.
        SchemaViolationError: output never validated — caller routes to review.
        OutputTruncatedError: the model ran out of output budget mid-JSON. Not
            retried here and not tried against the fallback model — both face the
            same ceiling. The caller must ask for *less* (fewer pages per call).
        PermanentError: our request is malformed; retrying will not help.
    """
    model_cls = SCHEMA_REGISTRY[request.schema_name]
    chain = [
        (settings.openrouter_primary_model, False),
        (settings.openrouter_fallback_model, True),
    ]

    open_models: list[str] = []
    longest_retry_after = 0.0
    last_schema_error: str | None = None

    for model, is_fallback in chain:
        if not model:
            continue

        decision = await cb.check(session, model)
        await session.commit()  # release the FOR UPDATE lock before the network call

        if not decision.allowed:
            open_models.append(model)
            longest_retry_after = max(longest_retry_after, decision.retry_after or 0.0)
            log.warning("llm.model_skipped", model=model, reason=decision.reason)
            continue

        try:
            result, meta = await _run_model(
                session, request, model_cls, model=model, is_fallback=is_fallback
            )
            meta.circuit_state = str(decision.state)
            return result, meta
        except OutputTruncatedError:
            # Not caught by the arm below (it is not a SchemaViolationError) and
            # deliberately not retried on the fallback model: every model in the
            # chain shares `llm_max_output_tokens`, so the next one truncates at
            # exactly the same place. Propagate to the caller, which can re-plan
            # with fewer pages per call. No breaker failure is recorded.
            raise
        except SchemaViolationError as exc:
            # Output never validated even after repair. Treat as a model-quality
            # failure so the breaker can react, then try the next model.
            last_schema_error = str(exc)
            await cb.record_failure(session, model, error=f"schema_violation: {exc}")
            await session.commit()
            log.warning("llm.schema_violation", model=model, error=str(exc))
            continue
        except _ModelUnavailable as exc:
            open_models.append(model)
            longest_retry_after = max(longest_retry_after, exc.retry_after or 0.0)
            continue

    if last_schema_error is not None:
        raise SchemaViolationError(
            f"No model produced schema-valid output. Last error: {last_schema_error}"
        )

    raise CircuitOpenError(
        f"All models unavailable: {', '.join(open_models) or 'none configured'}",
        retry_after=max(longest_retry_after, float(settings.cb_base_cooldown_seconds)),
        details={"models": open_models},
    )


class _ModelUnavailable(Exception):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("model unavailable")
        self.retry_after = retry_after


async def _run_model(
    session: AsyncSession,
    request: ChatRequest,
    model_cls: type[BaseModel],
    *,
    model: str,
    is_fallback: bool,
) -> tuple[BaseModel, CallMeta]:
    """Retry ladder + repair ladder for a single model."""
    body = _build_body(request, model=model, model_cls=model_cls)
    meta = CallMeta(model=model, is_fallback=is_fallback)

    last: _Attempt | None = None
    for attempt_no in range(1, settings.cb_retry_attempts + 1):
        meta.attempts = attempt_no
        last = await _attempt(body)
        meta.latency_ms = last.latency_ms

        if last.ok and last.payload is not None:
            _absorb_usage(last.payload, meta, request)

            # ── Ran out of output budget mid-JSON (PROJECT.md §5.1). ──
            # Not a model-quality failure and not a provider fault: we asked for
            # more line items than `max_tokens` could hold. Repairing re-asks the
            # same oversized question, and the fallback model has the same
            # ceiling, so both are skipped. Bail out to the caller, which owns the
            # only real fix — sending fewer pages per call.
            if _hit_output_limit(last.payload):
                await _log_call(
                    session, request, meta, success=False,
                    error_code="output_truncated",
                    error_message=(
                        f"finish_reason=length at max_tokens="
                        f"{body.get('max_tokens')}"
                    ),
                )
                await session.commit()
                log.warning(
                    "llm.output_truncated",
                    model=model,
                    max_tokens=body.get("max_tokens"),
                    completion_tokens=meta.completion_tokens,
                    chunk_index=request.chunk_index,
                )
                raise OutputTruncatedError(
                    "Model hit its output token limit; the JSON is incomplete.",
                    details={
                        "model": model,
                        "max_output_tokens": body.get("max_tokens"),
                        "completion_tokens": meta.completion_tokens,
                    },
                )

            content = _extract_content(last.payload)

            parsed, schema_error = _validate(content, model_cls)
            if parsed is not None:
                await cb.record_success(session, model)
                await _log_call(session, request, meta, success=True)
                await session.commit()
                return parsed, meta

            # ── Repair ladder: one shot, with the validator's own complaint ──
            log.info("llm.repairing", model=model, error=schema_error)
            repair_body = _build_repair_body(body, content, schema_error)
            repair = await _attempt(repair_body)
            meta.repaired = True
            meta.attempts = attempt_no

            if repair.ok and repair.payload is not None:
                _absorb_usage(repair.payload, meta, request)
                if _hit_output_limit(repair.payload):
                    await _log_call(
                        session, request, meta, success=False,
                        error_code="output_truncated",
                        error_message="repair reply also hit finish_reason=length",
                    )
                    await session.commit()
                    log.warning("llm.output_truncated", model=model, phase="repair")
                    raise OutputTruncatedError(
                        "Repair reply also hit the output token limit.",
                        details={"model": model, "max_output_tokens": body.get("max_tokens")},
                    )
                parsed, schema_error = _validate(_extract_content(repair.payload), model_cls)
                if parsed is not None:
                    await cb.record_success(session, model)
                    await _log_call(session, request, meta, success=True)
                    await session.commit()
                    return parsed, meta

            await _log_call(
                session, request, meta, success=False, error_code="schema_violation",
                error_message=schema_error,
            )
            await session.commit()
            raise SchemaViolationError(schema_error or "unparseable output")

        # ── Failure. Retry only if it is worth retrying. ──
        if last.permanent:
            await _log_call(
                session, request, meta, success=False,
                error_code=str(last.status_code), error_message=last.error,
            )
            await session.commit()
            raise PermanentError(
                f"OpenRouter rejected the request ({last.status_code}): {last.error}",
                details={"model": model, "status": last.status_code},
            )

        if attempt_no < settings.cb_retry_attempts:
            delay = last.retry_after or _backoff(attempt_no)
            log.warning(
                "llm.retrying", model=model, attempt=attempt_no,
                status=last.status_code, delay_seconds=round(delay, 2),
            )
            await asyncio.sleep(delay)

    # Retry budget exhausted.
    assert last is not None
    if last.trip_worthy:
        await cb.record_failure(session, model, error=last.error[:500])
    await _log_call(
        session, request, meta, success=False,
        error_code=str(last.status_code or "network"), error_message=last.error,
    )
    await session.commit()
    log.error("llm.model_exhausted", model=model, status=last.status_code, error=last.error)
    raise _ModelUnavailable(retry_after=last.retry_after)


def _build_body(
    request: ChatRequest, *, model: str, model_cls: type[BaseModel]
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": request.messages,
        # Determinism: financial extraction must be reproducible run to run.
        "temperature": settings.llm_temperature,
        "top_p": 1,
        "seed": 42,
        "max_tokens": request.max_output_tokens or settings.llm_max_output_tokens,
        "response_format": response_format_for(model_cls, request.schema_name),
        "provider": {
            # Only route to providers that actually honour temperature and
            # structured outputs — silent parameter-dropping would break both.
            "require_parameters": True,
            # We own model fallback so the breaker can observe every failure.
            "allow_fallbacks": False,
        },
        "usage": {"include": True},
    }
    body.update(request.extra_body)
    return body


def _build_repair_body(
    original: dict[str, Any], bad_output: str | None, error: str | None
) -> dict[str, Any]:
    body = dict(original)
    body["messages"] = [
        *original["messages"],
        {"role": "assistant", "content": bad_output or ""},
        {
            "role": "user",
            "content": (
                "Your previous response did not satisfy the required JSON schema.\n"
                f"Validation error:\n{error}\n\n"
                "Return ONLY corrected JSON matching the schema exactly. "
                "No explanation, no markdown fences."
            ),
        },
    ]
    return body


async def _attempt(body: dict[str, Any]) -> _Attempt:
    started = time.perf_counter()
    try:
        async with _get_semaphore():
            response = await _get_client().post("/chat/completions", json=body)
    except httpx.HTTPError as exc:
        return _Attempt(
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            exc=exc,
            latency_ms=int((time.perf_counter() - started) * 1000),
            trip_worthy=cb.is_trip_worthy(None, exc),
        )

    latency_ms = int((time.perf_counter() - started) * 1000)

    if response.status_code == 200:
        try:
            return _Attempt(ok=True, payload=response.json(), latency_ms=latency_ms)
        except json.JSONDecodeError as exc:
            return _Attempt(
                ok=False, status_code=200, error=f"non-JSON body: {exc}",
                latency_ms=latency_ms, trip_worthy=True,
            )

    status = response.status_code
    return _Attempt(
        ok=False,
        status_code=status,
        error=response.text[:500],
        latency_ms=latency_ms,
        retry_after=_parse_retry_after(response),
        trip_worthy=cb.is_trip_worthy(status, None),
        # 4xx other than the throttle/conflict family means our request is wrong.
        permanent=400 <= status < 500 and status not in (408, 409, 429),
    )


def _parse_retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return None


def _backoff(attempt: int) -> float:
    """Exponential backoff with full jitter — avoids a thundering herd of workers
    all retrying the same provider on the same schedule."""
    base = min(2.0 ** (attempt - 1), 30.0)
    return random.uniform(0.0, base) + 0.5  # noqa: S311 - jitter, not a security primitive


# Providers disagree on spelling. OpenRouter normalises to `finish_reason`, but
# passes the upstream value through as `native_finish_reason` — Gemini says
# "MAX_TOKENS", Anthropic "max_tokens". Check both, case-insensitively.
_TRUNCATION_REASONS = {"length", "max_tokens", "maxtokens", "model_length"}


def _hit_output_limit(payload: dict[str, Any]) -> bool:
    """True when the model stopped because it ran out of output tokens.

    The distinction matters: the body we get back is *valid JSON prefix*, not a
    schema violation. Treating it as one would burn a repair call and a fallback
    call against a ceiling neither can move, and would trip the breaker on a
    perfectly healthy provider.
    """
    try:
        choice = payload["choices"][0]
    except (KeyError, IndexError, TypeError):
        return False
    if not isinstance(choice, dict):
        return False
    for key in ("finish_reason", "native_finish_reason"):
        reason = choice.get(key)
        if isinstance(reason, str) and reason.strip().lower() in _TRUNCATION_REASONS:
            return True
    return False


def _extract_content(payload: dict[str, Any]) -> str | None:
    try:
        return payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None


def _validate[M: BaseModel](content: str | None, model_cls: type[M]) -> tuple[M | None, str | None]:
    if not content:
        return None, "empty response content"

    text = content.strip()
    # Some providers still wrap structured output in fences despite strict mode.
    if text.startswith("```"):
        text = text.split("```", 2)[1] if text.count("```") >= 2 else text.lstrip("`")
        if text.lstrip().startswith("json"):
            text = text.lstrip()[4:]
        text = text.strip("`").strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON: {exc}"

    try:
        return model_cls.model_validate(data), None
    except PydanticValidationError as exc:
        return None, json.dumps(exc.errors(include_url=False))[:2000]


def _absorb_usage(payload: dict[str, Any], meta: CallMeta, request: ChatRequest) -> None:
    usage = payload.get("usage") or {}
    meta.prompt_tokens = usage.get("prompt_tokens")
    meta.completion_tokens = usage.get("completion_tokens")
    cost = usage.get("cost")
    if cost is not None:
        meta.cost_usd = Decimal(str(cost))

    # Calibrate the vision token estimator against reality (PROJECT.md §5.1).
    if request.image_count and meta.prompt_tokens:
        details = usage.get("prompt_tokens_details") or {}
        image_tokens = details.get("image_tokens")
        if image_tokens:
            vision_calibrator.observe(
                meta.model, image_count=request.image_count, actual_image_tokens=int(image_tokens)
            )


async def _log_call(
    session: AsyncSession,
    request: ChatRequest,
    meta: CallMeta,
    *,
    success: bool,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    """Append to `llm_call_log`. Metadata only — never prompt or invoice text."""
    session.add(
        LLMCallLog(
            invoice_id=request.invoice_id,
            document_id=request.document_id,
            purpose=request.purpose,
            model=meta.model,
            is_fallback=meta.is_fallback,
            chunk_index=request.chunk_index,
            chunk_total=request.chunk_total,
            prompt_tokens=meta.prompt_tokens,
            completion_tokens=meta.completion_tokens,
            cost_usd=meta.cost_usd,
            latency_ms=meta.latency_ms,
            attempt=meta.attempts,
            circuit_state=meta.circuit_state,
            success=success,
            error_code=error_code,
            error_message=(error_message or "")[:2000] or None,
        )
    )

"""LlamaParse agentic-tier client (PROJECT.md §1 stage 3, §11).

The hosted API is a three-step dance: upload the file, poll the job, fetch the
result. We hit the REST endpoints directly with `httpx` rather than going through
the `llama_cloud` SDK — the SDK's parsing surface is synchronous, and a blocking
poll loop on the event loop would stall every other document in the batch.

**Results are cached in Postgres forever, keyed by `(sha256, tier, version)`.**
LlamaParse's own cache expires after 48 hours; ours does not. Re-uploading the
same PDF therefore costs zero credits and returns instantly, which is what makes
"just upload it again" a safe thing for a user to do.

Endpoint contract, verified against the live API:

    POST /api/v1/parsing/upload      multipart: file, tier, version -> {id, status}
    GET  /api/v1/parsing/job/{id}    -> {status: PENDING|SUCCESS|PARTIAL_SUCCESS|ERROR|CANCELED}
    GET  /api/v1/parsing/job/{id}/result/json
         -> {pages: [{page, md, text, pageHeaderMarkdown, pageFooterMarkdown, confidence}],
             job_metadata: {credits_used, job_pages, job_is_cache_hit}}

Note that an invalid tier/version pair is accepted at upload and only fails when
the job runs, with `error_code = INVALID_TIER_VERSION_COMBINATION`. That is a
configuration error, so it raises `PermanentError` — retrying it forever would
just burn queue attempts.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ParseError, PermanentError, RetryableError
from app.core.logging import get_logger
from app.db.models import ParseCache
from app.llm.token_budget import count_text_tokens

log = get_logger(__name__)

API_ROOT = "https://api.cloud.llamaindex.ai/api/v1/parsing"

_TERMINAL_OK = {"SUCCESS", "PARTIAL_SUCCESS"}
_TERMINAL_BAD = {"ERROR", "CANCELED"}

# Job-level failures that will never succeed on retry: they describe a bad
# request, not a bad moment.
_PERMANENT_ERROR_CODES = {
    "INVALID_TIER_VERSION_COMBINATION",
    "UNSUPPORTED_FILE_TYPE",
    "FILE_TOO_LARGE",
    "PASSWORD_PROTECTED",
    "CORRUPTED_FILE",
}

_client: httpx.AsyncClient | None = None
_semaphore: asyncio.Semaphore | None = None


@dataclass(frozen=True, slots=True)
class ParsedPage:
    page_no: int
    markdown: str
    token_count: int
    header: str = ""
    footer: str = ""
    confidence: float | None = None


@dataclass(slots=True)
class ParseResult:
    sha256: str
    tier: str
    version: str
    pages: list[ParsedPage] = field(default_factory=list)
    credits_used: int = 0
    from_cache: bool = False

    @property
    def page_count(self) -> int:
        return len(self.pages)

    @property
    def markdown_by_page(self) -> dict[str, str]:
        """JSONB-friendly form: string keys, as stored in `parse_cache`."""
        return {str(p.page_no): p.markdown for p in self.pages}

    @property
    def token_count_by_page(self) -> dict[str, int]:
        return {str(p.page_no): p.token_count for p in self.pages}


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        settings.require("llama_cloud_api_key")
        _client = httpx.AsyncClient(
            base_url=API_ROOT,
            timeout=httpx.Timeout(settings.llamaparse_timeout_seconds, connect=15.0),
            headers={"Authorization": f"Bearer {settings.llama_cloud_api_key}"},
            limits=httpx.Limits(max_connections=settings.llamaparse_max_concurrency * 2),
        )
    return _client


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(settings.llamaparse_max_concurrency)
    return _semaphore


async def close_client() -> None:
    global _client, _semaphore
    if _client is not None:
        await _client.aclose()
    _client = None
    _semaphore = None


# ══════════════════════════════════════════════════════════════════════════════
# Cache
# ══════════════════════════════════════════════════════════════════════════════
async def load_cached(session: AsyncSession, sha256: str) -> ParseResult | None:
    """Return a previously parsed result for this file, if we have one."""
    row = (
        await session.execute(
            select(ParseCache).where(
                ParseCache.sha256 == sha256,
                ParseCache.tier == settings.llamaparse_tier,
                ParseCache.version == settings.llamaparse_version,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None

    tokens = row.token_count_by_page or {}
    pages = [
        ParsedPage(
            page_no=int(page_no),
            markdown=markdown,
            token_count=int(tokens.get(page_no) or count_text_tokens(markdown)),
        )
        for page_no, markdown in sorted(
            (row.markdown_by_page or {}).items(), key=lambda kv: int(kv[0])
        )
    ]
    log.info("llamaparse.cache_hit", sha256=sha256[:12], pages=len(pages))
    return ParseResult(
        sha256=sha256,
        tier=row.tier,
        version=row.version,
        pages=pages,
        credits_used=row.credits_used or 0,
        from_cache=True,
    )


async def store_cached(session: AsyncSession, result: ParseResult) -> None:
    """Persist a parse result. Idempotent — a concurrent worker may have won."""
    await session.execute(
        pg_insert(ParseCache)
        .values(
            sha256=result.sha256,
            tier=result.tier,
            version=result.version,
            page_count=result.page_count,
            markdown_by_page=result.markdown_by_page,
            token_count_by_page=result.token_count_by_page,
            credits_used=result.credits_used,
        )
        .on_conflict_do_nothing(index_elements=["sha256", "tier", "version"])
    )


# ══════════════════════════════════════════════════════════════════════════════
# Parse
# ══════════════════════════════════════════════════════════════════════════════
async def parse(
    session: AsyncSession,
    *,
    sha256: str,
    data: bytes,
    filename: str,
    use_cache: bool = True,
) -> ParseResult:
    """Parse a PDF to per-page Markdown, using the cache when possible."""
    if use_cache:
        cached = await load_cached(session, sha256)
        if cached is not None:
            return cached

    async with _get_semaphore():
        job_id = await _upload(data, filename)
        await _await_completion(job_id)
        payload = await _fetch_result(job_id)

    result = _to_result(sha256, payload)
    await store_cached(session, result)

    log.info(
        "llamaparse.parsed",
        sha256=sha256[:12],
        job_id=job_id,
        pages=result.page_count,
        credits=result.credits_used,
    )
    return result


async def _upload(data: bytes, filename: str) -> str:
    try:
        response = await _get_client().post(
            "/upload",
            files={"file": (filename, data, "application/pdf")},
            data={
                "tier": settings.llamaparse_tier,
                # The API rejects a tier without a version pinned alongside it.
                "version": settings.llamaparse_version,
            },
        )
    except httpx.HTTPError as exc:
        raise RetryableError(f"LlamaParse upload failed: {exc}") from exc

    _raise_for_status(response, "upload")
    job_id = response.json().get("id")
    if not job_id:
        raise ParseError("LlamaParse upload returned no job id")
    return str(job_id)


async def _await_completion(job_id: str) -> None:
    """Poll until the job reaches a terminal state or we run out of patience."""
    deadline = asyncio.get_running_loop().time() + settings.llamaparse_timeout_seconds
    interval = settings.llamaparse_poll_interval_seconds

    while True:
        try:
            response = await _get_client().get(f"/job/{job_id}")
        except httpx.HTTPError as exc:
            raise RetryableError(f"LlamaParse status poll failed: {exc}") from exc

        _raise_for_status(response, "status")
        payload = response.json()
        status = str(payload.get("status", "")).upper()

        if status in _TERMINAL_OK:
            if status == "PARTIAL_SUCCESS":
                log.warning("llamaparse.partial_success", job_id=job_id)
            return

        if status in _TERMINAL_BAD:
            code = payload.get("error_code") or ""
            message = payload.get("error_message") or status
            if code in _PERMANENT_ERROR_CODES:
                raise PermanentError(
                    f"LlamaParse cannot parse this document: {message}",
                    details={"job_id": job_id, "error_code": code},
                )
            raise RetryableError(
                f"LlamaParse job failed: {message}",
                details={"job_id": job_id, "error_code": code},
            )

        if asyncio.get_running_loop().time() >= deadline:
            raise RetryableError(
                f"LlamaParse job {job_id} did not finish within "
                f"{settings.llamaparse_timeout_seconds:.0f}s (last status {status})"
            )

        await asyncio.sleep(interval)
        # Ease off gradually: agentic parses of long documents take minutes, and
        # polling every 3s for 15 minutes is pointless load on both ends.
        interval = min(interval * 1.25, 15.0)


async def _fetch_result(job_id: str) -> dict[str, Any]:
    """Fetch the per-page JSON result.

    `result/markdown` returns one flat concatenated string; we need the per-page
    breakdown because chunking is page-atomic (PROJECT.md §5).
    """
    try:
        response = await _get_client().get(f"/job/{job_id}/result/json")
    except httpx.HTTPError as exc:
        raise RetryableError(f"LlamaParse result fetch failed: {exc}") from exc

    _raise_for_status(response, "result")
    return response.json()


def _to_result(sha256: str, payload: dict[str, Any]) -> ParseResult:
    metadata = payload.get("job_metadata") or {}
    pages: list[ParsedPage] = []

    for raw in payload.get("pages") or []:
        markdown = (raw.get("md") or raw.get("text") or "").strip()
        page_no = int(raw.get("page") or len(pages) + 1)
        pages.append(
            ParsedPage(
                page_no=page_no,
                markdown=markdown,
                token_count=count_text_tokens(markdown),
                header=(raw.get("pageHeaderMarkdown") or "").strip(),
                footer=(raw.get("pageFooterMarkdown") or "").strip(),
                confidence=raw.get("confidence"),
            )
        )

    if not pages:
        raise ParseError("LlamaParse returned no pages for this document")

    pages.sort(key=lambda p: p.page_no)
    return ParseResult(
        sha256=sha256,
        tier=settings.llamaparse_tier,
        version=settings.llamaparse_version,
        pages=pages,
        credits_used=int(metadata.get("credits_used") or 0),
    )


def _raise_for_status(response: httpx.Response, phase: str) -> None:
    if response.status_code < 300:
        return

    body = response.text[:400]
    status = response.status_code

    if status in (401, 403):
        raise PermanentError(
            f"LlamaParse rejected our credentials ({status}). Check LLAMA_CLOUD_API_KEY."
        )
    if status == 429:
        retry_after = response.headers.get("retry-after")
        raise RetryableError(
            "LlamaParse rate limit reached",
            retry_after=float(retry_after) if retry_after else 30.0,
        )
    if 400 <= status < 500:
        raise PermanentError(f"LlamaParse {phase} rejected ({status}): {body}")

    raise RetryableError(f"LlamaParse {phase} failed ({status}): {body}")

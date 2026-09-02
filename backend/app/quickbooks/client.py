"""QuickBooks Online API client (PROJECT.md §9).

Wraps every call with the four things that make an accounting integration
survivable: a valid access token, the per-realm rate limiter, the retry ladder,
and an error taxonomy that distinguishes *transport* problems from *data*
problems.

Error taxonomy — the classification matters more than the retrying:

| Condition            | Action                                                    |
|----------------------|-----------------------------------------------------------|
| 401                  | refresh the token once, retry once                        |
| 429                  | drain the shared bucket, honour `Retry-After`, retry      |
| 5xx / network        | retry with exponential backoff + jitter                   |
| 6xxx business fault  | **never retry** — surface the Intuit message to a human   |
| other 4xx            | permanent; our request is wrong                           |

A 6xxx fault means QuickBooks understood us perfectly and refused: a duplicate
document number, a closed period, a vendor that cannot take that currency.
Retrying is pointless and, in the duplicate case, actively dangerous — the
correct response is a review task showing exactly what Intuit objected to.
"""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import (
    PermanentError,
    QuickBooksBusinessFault,
    QuickBooksError,
    RetryableError,
)
from app.core.logging import get_logger
from app.quickbooks import oauth, rate_limiter

log = get_logger(__name__)

MAX_ATTEMPTS = 4

_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(60.0, connect=15.0),
            limits=httpx.Limits(max_connections=settings.qbo_max_concurrency * 2),
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


@dataclass(frozen=True, slots=True)
class Fault:
    """A parsed Intuit fault. `code` is the 4- or 5-digit Intuit error number."""

    code: str
    message: str
    detail: str
    element: str | None = None

    @property
    def is_business_fault(self) -> bool:
        """6xxx codes are business-rule rejections — data, not transport."""
        return self.code.startswith("6")

    @property
    def is_duplicate(self) -> bool:
        # 6140: Duplicate Document Number.
        return self.code == "6140"

    def human_message(self) -> str:
        parts = [self.message]
        if self.detail and self.detail != self.message:
            parts.append(self.detail)
        return " — ".join(p for p in parts if p)


def parse_fault(payload: dict[str, Any] | None) -> Fault | None:
    """Pull the first fault out of an Intuit error envelope."""
    if not payload:
        return None
    fault = payload.get("Fault") or payload.get("fault")
    if not fault:
        return None
    errors = fault.get("Error") or fault.get("error") or []
    if not errors:
        return None

    first = errors[0]
    return Fault(
        code=str(first.get("code", "")),
        message=str(first.get("Message") or first.get("message") or ""),
        detail=str(first.get("Detail") or first.get("detail") or ""),
        element=first.get("element"),
    )


async def request(
    session: AsyncSession,
    *,
    realm_id: str,
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Make one QuickBooks API call with the full resilience ladder.

    `path` is relative to the company endpoint, e.g. `"bill"` or `"query"`.
    """
    url = f"{settings.qbo_api_base}/v3/company/{realm_id}/{path.lstrip('/')}"
    query = {"minorversion": settings.qbo_minor_version, **(params or {})}

    refreshed = False
    last_error = ""

    for attempt in range(1, MAX_ATTEMPTS + 1):
        await rate_limiter.acquire(session, realm_id)
        token = await oauth.get_access_token(session, realm_id)

        try:
            async with rate_limiter.concurrency_gate(realm_id):
                response = await _get_client().request(
                    method,
                    url,
                    params=query,
                    json=json_body,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                )
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt == MAX_ATTEMPTS:
                raise RetryableError(f"QuickBooks unreachable: {last_error}") from exc
            await asyncio.sleep(_backoff(attempt))
            continue

        status = response.status_code

        if status < 300:
            if not response.content:
                return {}
            try:
                return response.json()
            except ValueError as exc:
                raise QuickBooksError(
                    f"QuickBooks returned a non-JSON success body: {response.text[:200]}"
                ) from exc

        payload = _safe_json(response)
        fault = parse_fault(payload)

        # ── 401: the token died mid-flight. Refresh once, retry once. ──
        if status == 401 and not refreshed:
            log.info("qbo.token_expired_midflight", realm_id=realm_id)
            await oauth.refresh_access_token(session, realm_id)
            refreshed = True
            continue

        # ── 429: honour their clock, and slow every worker down, not just us. ──
        if status == 429:
            retry_after = _retry_after(response)
            await rate_limiter.penalise(session, realm_id, seconds=retry_after)
            if attempt == MAX_ATTEMPTS:
                raise RetryableError(
                    "QuickBooks rate limit exceeded", retry_after=retry_after
                )
            await asyncio.sleep(retry_after)
            continue

        # ── 6xxx: a data problem. Never retry; a human needs to see this. ──
        if fault is not None and fault.is_business_fault:
            log.warning(
                "qbo.business_fault",
                realm_id=realm_id, code=fault.code, message=fault.message[:200],
            )
            raise QuickBooksBusinessFault(
                fault.human_message(),
                details={
                    "intuit_code": fault.code,
                    "element": fault.element,
                    "is_duplicate": fault.is_duplicate,
                    "status": status,
                },
            )

        if status >= 500:
            last_error = f"{status}: {response.text[:300]}"
            if attempt == MAX_ATTEMPTS:
                raise RetryableError(f"QuickBooks server error — {last_error}")
            await asyncio.sleep(_backoff(attempt))
            continue

        # Remaining 4xx: our request is malformed. Retrying cannot help.
        message = fault.human_message() if fault else response.text[:300]
        raise PermanentError(
            f"QuickBooks rejected the request ({status}): {message}",
            details={"status": status, "intuit_code": fault.code if fault else None},
        )

    raise RetryableError(f"QuickBooks call failed after {MAX_ATTEMPTS} attempts: {last_error}")


def _safe_json(response: httpx.Response) -> dict[str, Any] | None:
    try:
        return response.json()
    except ValueError:
        return None


def _retry_after(response: httpx.Response) -> float:
    raw = response.headers.get("retry-after")
    if raw:
        try:
            return max(float(raw), 1.0)
        except ValueError:
            pass
    return 60.0


def _backoff(attempt: int) -> float:
    """Exponential backoff with full jitter, so N workers hitting the same
    struggling realm do not all retry on the same schedule."""
    ceiling = min(2.0**attempt, 30.0)
    return random.uniform(0.5, ceiling)  # noqa: S311 - jitter, not a security primitive


# ══════════════════════════════════════════════════════════════════════════════
# Convenience wrappers
# ══════════════════════════════════════════════════════════════════════════════
async def query(session: AsyncSession, *, realm_id: str, statement: str) -> list[dict[str, Any]]:
    """Run a QuickBooks SQL-ish query and return the rows.

    The response nests results under the entity name, which varies per query, so
    we pull whichever key is not `maxResults`/`startPosition`/`totalCount`.
    """
    payload = await request(
        session, realm_id=realm_id, method="GET", path="query", params={"query": statement}
    )
    response = payload.get("QueryResponse") or {}
    for _key, value in response.items():
        if isinstance(value, list):
            return value
    return []


# Entities this client is allowed to query. An allowlist rather than free-form
# interpolation: `select_from` reaches a query string, and even though every
# call site passes a literal today, one future caller threading a request
# parameter through here would be a query-injection bug.
QUERYABLE_ENTITIES = frozenset(
    {"Vendor", "Account", "Term", "TaxCode", "TaxRate", "Bill", "CompanyInfo", "Preferences"}
)


async def query_all(
    session: AsyncSession, *, realm_id: str, select_from: str, where: str = "", page_size: int = 200
) -> list[dict[str, Any]]:
    """Page through a query until QuickBooks stops returning full pages.

    QuickBooks caps a single response at 1000 rows and has no cursor — pagination
    is `STARTPOSITION`/`MAXRESULTS`, which is 1-indexed.

    `where` must be a caller-controlled literal, never user input; `select_from`
    is checked against `QUERYABLE_ENTITIES`.
    """
    if select_from not in QUERYABLE_ENTITIES:
        raise ValueError(
            f"{select_from!r} is not a queryable QuickBooks entity. "
            f"Allowed: {sorted(QUERYABLE_ENTITIES)}"
        )

    rows: list[dict[str, Any]] = []
    start = 1

    while True:
        clause = f" WHERE {where}" if where else ""
        # S608 is suppressed here because this is Intuit's query language sent
        # over HTTPS, not SQL against our own database, and the entity name has
        # already been checked against QUERYABLE_ENTITIES above.
        statement = (
            f"SELECT * FROM {select_from}{clause} "  # noqa: S608
            f"STARTPOSITION {start} MAXRESULTS {page_size}"
        )
        page = await query(session, realm_id=realm_id, statement=statement)
        rows.extend(page)
        if len(page) < page_size:
            return rows
        start += page_size


async def company_info(session: AsyncSession, *, realm_id: str) -> dict[str, Any]:
    payload = await request(
        session, realm_id=realm_id, method="GET", path=f"companyinfo/{realm_id}"
    )
    return payload.get("CompanyInfo", {})


async def cdc(
    session: AsyncSession, *, realm_id: str, entities: list[str], changed_since: str
) -> dict[str, list[dict[str, Any]]]:
    """Change Data Capture — everything touched since `changed_since` (ISO-8601).

    Far cheaper than a full re-query on every sync, which is why it runs every 15
    minutes while the full reconcile only runs nightly.
    """
    payload = await request(
        session,
        realm_id=realm_id,
        method="GET",
        path="cdc",
        params={"entities": ",".join(entities), "changedSince": changed_since},
    )

    out: dict[str, list[dict[str, Any]]] = {name: [] for name in entities}
    for response in payload.get("CDCResponse", []):
        for query_response in response.get("QueryResponse", []):
            for key, value in query_response.items():
                if isinstance(value, list) and key in out:
                    out[key].extend(value)
    return out

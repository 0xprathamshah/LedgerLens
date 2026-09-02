"""QuickBooks OAuth 2.0 (PROJECT.md §9, §10).

Authorization-code flow. Access and refresh tokens are **encrypted at rest** with
AES-GCM, and the AAD binds each ciphertext to its `realm_id` so a token row copied
into another realm simply fails to decrypt.

The subtle part is refresh. Intuit rotates the refresh token on every use and
invalidates the previous one. Two workers refreshing concurrently therefore race:
both read the same refresh token, both call Intuit, one wins, and the loser has
just persisted a token that Intuit already revoked — the connection is dead until
someone re-authorises by hand.

A **Postgres transaction-scoped advisory lock** (`pg_advisory_xact_lock`) keyed on
the realm serialises that. The second worker blocks, then re-reads the row and
finds a valid access token already there, so it never calls Intuit at all.

    ┌── worker A ──────────┐            ┌── worker B ──┐
    │ take xact lock       │            │ wait on lock │
    │ refresh at Intuit    │            │              │
    │ write tokens         │            │              │
    │ COMMIT ──────────────┼───────────▶│ re-read: ok  │
    │  (publishes tokens   │            │ no API call  │
    │   AND drops lock)    │            │              │
    └──────────────────────┘            └──────────────┘

Transaction scope rather than session scope is deliberate. A session-scoped lock
needs an explicit `pg_advisory_unlock`, but the commit that publishes the new
tokens can return the connection to the pool first — so the unlock might run on a
different connection and quietly release nothing. Transaction scope also makes the
handover atomic: the lock drops in the same instant the tokens become visible, so
the waiting worker can never see an unlocked-but-stale row.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.crypto import decrypt, encrypt
from app.core.errors import (
    NotFoundError,
    PermanentError,
    QuickBooksError,
    RetryableError,
)
from app.core.logging import get_logger
from app.db.models import QBOConnection

log = get_logger(__name__)

AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"  # noqa: S105 - a URL, not a secret
REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"

SCOPE = "com.intuit.quickbooks.accounting"

# Refresh this far before actual expiry. An access token that expires mid-flight
# turns a successful bill push into an ambiguous one, and ambiguity at push time
# is the expensive kind (PROJECT.md §9).
REFRESH_MARGIN = timedelta(minutes=5)

# Advisory-lock namespace. Any constant works; a fixed one keeps LedgerLens locks
# from colliding with anything else using advisory locks in this database.
_LOCK_NAMESPACE = 0x4C4C_0001  # "LL" + 1 — token refresh. Sync uses +2.


@dataclass(frozen=True, slots=True)
class TokenResponse:
    access_token: str
    refresh_token: str
    expires_in: int
    refresh_expires_in: int | None = None

    @property
    def access_expires_at(self) -> datetime:
        return datetime.now(UTC) + timedelta(seconds=self.expires_in)

    @property
    def refresh_expires_at(self) -> datetime | None:
        if self.refresh_expires_in is None:
            return None
        return datetime.now(UTC) + timedelta(seconds=self.refresh_expires_in)


def authorize_url(state: str | None = None) -> tuple[str, str]:
    """Build the consent URL. Returns `(url, state)`.

    `state` is a CSRF token: it is stored in the caller's session and must come
    back unchanged, otherwise the callback is somebody else's redirect.
    """
    settings.require("qbo_client_id", "qbo_redirect_uri")
    state = state or secrets.token_urlsafe(24)
    query = urlencode(
        {
            "client_id": settings.qbo_client_id,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": settings.qbo_redirect_uri,
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}", state


async def exchange_code(code: str) -> TokenResponse:
    """Swap the authorization code for tokens."""
    return await _token_request(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.qbo_redirect_uri,
        }
    )


async def _token_request(payload: dict[str, str]) -> TokenResponse:
    settings.require("qbo_client_id", "qbo_client_secret")

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            response = await client.post(
                TOKEN_URL,
                data=payload,
                auth=(settings.qbo_client_id, settings.qbo_client_secret),
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise RetryableError(f"Could not reach the Intuit token service: {exc}") from exc

    if response.status_code >= 400:
        body = response.text[:400]
        if response.status_code in (400, 401):
            # invalid_grant means the refresh token is spent or revoked. No retry
            # will fix that — a human must reconnect the QuickBooks company.
            raise PermanentError(
                f"Intuit rejected the token request ({response.status_code}): {body}. "
                "The QuickBooks connection needs to be re-authorised.",
                details={"status": response.status_code},
            )
        raise RetryableError(f"Intuit token request failed ({response.status_code}): {body}")

    data = response.json()
    return TokenResponse(
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        expires_in=int(data.get("expires_in", 3600)),
        refresh_expires_in=(
            int(data["x_refresh_token_expires_in"])
            if "x_refresh_token_expires_in" in data
            else None
        ),
    )


# ══════════════════════════════════════════════════════════════════════════════
# Persistence
# ══════════════════════════════════════════════════════════════════════════════
async def save_connection(
    session: AsyncSession,
    *,
    realm_id: str,
    tokens: TokenResponse,
    company_name: str | None = None,
    home_currency: str | None = None,
    multicurrency_enabled: bool = False,
) -> QBOConnection:
    """Create or update the connection row, encrypting both tokens."""
    connection = (
        await session.execute(select(QBOConnection).where(QBOConnection.realm_id == realm_id))
    ).scalar_one_or_none()

    if connection is None:
        connection = QBOConnection(realm_id=realm_id, environment=settings.qbo_environment)
        session.add(connection)

    _apply_tokens(connection, tokens, realm_id=realm_id)
    connection.environment = settings.qbo_environment
    connection.is_active = True
    if company_name:
        connection.company_name = company_name
    if home_currency:
        connection.home_currency = home_currency
    connection.multicurrency_enabled = multicurrency_enabled

    log.info("qbo.connection_saved", realm_id=realm_id, company=company_name)
    return connection


def _apply_tokens(connection: QBOConnection, tokens: TokenResponse, *, realm_id: str) -> None:
    # AAD binds the ciphertext to this realm: a row copied to another realm's
    # connection will not decrypt, so a database-level mix-up fails loudly.
    connection.access_token_enc = encrypt(tokens.access_token, aad=realm_id)
    connection.refresh_token_enc = encrypt(tokens.refresh_token, aad=realm_id)
    connection.access_expires_at = tokens.access_expires_at
    if tokens.refresh_expires_at is not None:
        connection.refresh_expires_at = tokens.refresh_expires_at


async def get_connection(session: AsyncSession, realm_id: str) -> QBOConnection:
    connection = (
        await session.execute(select(QBOConnection).where(QBOConnection.realm_id == realm_id))
    ).scalar_one_or_none()
    if connection is None:
        raise NotFoundError(f"No QuickBooks connection for realm {realm_id}")
    if not connection.is_active:
        raise QuickBooksError(
            f"The QuickBooks connection for realm {realm_id} is disconnected. "
            "Reconnect it in Settings."
        )
    return connection


async def active_connection(session: AsyncSession) -> QBOConnection | None:
    """The single active connection, if there is one.

    v1 connects one company. The data model is already per-realm, so supporting
    several later is a routing change, not a migration.
    """
    return (
        await session.execute(
            select(QBOConnection)
            .where(QBOConnection.is_active.is_(True))
            .order_by(QBOConnection.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


# ══════════════════════════════════════════════════════════════════════════════
# Access-token acquisition
# ══════════════════════════════════════════════════════════════════════════════
def _needs_refresh(connection: QBOConnection) -> bool:
    expires_at = connection.access_expires_at
    if expires_at is None:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return datetime.now(UTC) + REFRESH_MARGIN >= expires_at


async def get_access_token(session: AsyncSession, realm_id: str) -> str:
    """Return a usable access token, refreshing under an advisory lock if needed."""
    connection = await get_connection(session, realm_id)

    if not _needs_refresh(connection):
        return decrypt(connection.access_token_enc, aad=realm_id)

    return await refresh_access_token(session, realm_id)


async def refresh_access_token(session: AsyncSession, realm_id: str) -> str:
    """Refresh the access token, serialised across workers by an advisory lock.

    Intuit rotates the refresh token on every use and invalidates the old one, so
    two concurrent refreshes leave one worker holding a revoked token. The lock
    makes the second worker wait and then discover the first worker's fresh token
    already persisted.

    The lock is **transaction-scoped** (`pg_advisory_xact_lock`), not
    session-scoped, and that choice is load-bearing. A session-scoped lock would
    have to be released explicitly, but the commit that publishes the new tokens
    can hand the connection back to the pool — so the later `pg_advisory_unlock`
    could run on a different connection and silently fail to release anything.
    Transaction scope also gives us the release for free at exactly the right
    moment: the lock drops in the same instant the new tokens become visible, so
    the waiting worker can never observe an unlocked-but-stale state.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:ns, :key)"),
        {"ns": _LOCK_NAMESPACE, "key": realm_lock_key(realm_id)},
    )

    # Drop anything cached before we blocked; the winner's tokens were written
    # after our identity map was populated.
    session.expire_all()
    connection = await get_connection(session, realm_id)

    # Someone else refreshed while we waited. This is the common path under load
    # and the reason the lock pays for itself.
    if not _needs_refresh(connection):
        log.debug("qbo.refresh_skipped", realm_id=realm_id, reason="already refreshed")
        return decrypt(connection.access_token_enc, aad=realm_id)

    refresh_token = decrypt(connection.refresh_token_enc, aad=realm_id)
    log.info("qbo.refreshing_token", realm_id=realm_id)

    try:
        tokens = await _token_request(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )
    except PermanentError:
        # The refresh token is spent. Mark the connection dead so the UI can
        # prompt for reconnection instead of every job failing mysteriously.
        connection.is_active = False
        await session.commit()
        log.error("qbo.connection_expired", realm_id=realm_id)
        raise

    _apply_tokens(connection, tokens, realm_id=realm_id)
    # Commit publishes the tokens and releases the lock atomically.
    await session.commit()
    log.info("qbo.token_refreshed", realm_id=realm_id)
    return tokens.access_token


def realm_lock_key(realm_id: str) -> int:
    """Stable 32-bit signed advisory-lock key for this realm.

    `hash()` is salted per process in Python and would give different workers
    different lock keys for the same realm — which is exactly the bug the lock
    exists to prevent.

    Shared with `sync.py`, which locks the same realm under a *different*
    namespace: a masters sync and a token refresh must not block each other.
    """
    import zlib

    return zlib.crc32(realm_id.encode()) & 0x7FFF_FFFF


async def disconnect(session: AsyncSession, realm_id: str) -> None:
    """Revoke the refresh token at Intuit and deactivate the local row."""
    connection = await get_connection(session, realm_id)
    refresh_token = decrypt(connection.refresh_token_enc, aad=realm_id)

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            await client.post(
                REVOKE_URL,
                json={"token": refresh_token},
                auth=(settings.qbo_client_id, settings.qbo_client_secret),
            )
    except httpx.HTTPError as exc:
        # Revocation is best-effort. Failing to reach Intuit must not stop us
        # from marking the connection inactive locally.
        log.warning("qbo.revoke_failed", realm_id=realm_id, error=str(exc))

    connection.is_active = False
    log.info("qbo.disconnected", realm_id=realm_id)

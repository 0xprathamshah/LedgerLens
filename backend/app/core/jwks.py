"""Async JWKS client for Neon Managed Better Auth (PROJECT.md §10).

Neon signs its JWTs with **EdDSA (Ed25519)**, and the JWKS publishes them as OKP
keys. PyJWT ships a `PyJWKClient`, but it fetches over blocking `urllib` — one
cold key fetch would stall the whole event loop — so we do it over `httpx` with
our own cache instead.

Cache strategy: keys are held for `CACHE_TTL`, and an unknown `kid` triggers one
immediate refetch (rate-limited). That handles key rotation without a restart and
without letting a bogus `kid` turn into a JWKS request flood.
"""

from __future__ import annotations

import asyncio
import base64
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from app.core.errors import AuthenticationError
from app.core.logging import get_logger

log = get_logger(__name__)

CACHE_TTL_SECONDS = 3600.0
# Never refetch more often than this, even on repeated unknown-kid misses.
MIN_REFETCH_INTERVAL_SECONDS = 30.0
FETCH_TIMEOUT_SECONDS = 10.0


def _b64url_decode(value: str) -> bytes:
    """Decode base64url without required padding."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _to_public_key(jwk: dict[str, Any]) -> Any:
    """Build a public key object from a JWK.

    Ed25519 (OKP) is what Neon actually issues; EC and RSA are handled too so a
    future change of signing algorithm does not require a code change here.
    """
    kty = jwk.get("kty")
    if kty == "OKP":
        if jwk.get("crv") != "Ed25519":
            raise AuthenticationError(f"Unsupported OKP curve: {jwk.get('crv')}")
        return Ed25519PublicKey.from_public_bytes(_b64url_decode(jwk["x"]))
    if kty in ("EC", "RSA"):
        return jwt.PyJWK(jwk).key
    raise AuthenticationError(f"Unsupported JWK key type: {kty}")


@dataclass
class JWKSCache:
    url: str
    _keys: dict[str, Any] = field(default_factory=dict)
    _fetched_at: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def _fetch(self) -> None:
        try:
            async with httpx.AsyncClient(timeout=FETCH_TIMEOUT_SECONDS) as client:
                response = await client.get(self.url)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPError as exc:
            log.error("jwks.fetch_failed", url=self.url, error=str(exc))
            # Keep serving stale keys if we have them — a transient JWKS outage
            # should not sign every user out.
            if not self._keys:
                raise AuthenticationError("Could not fetch signing keys") from exc
            return

        keys: dict[str, Any] = {}
        for jwk in payload.get("keys", []):
            kid = jwk.get("kid")
            if not kid:
                continue
            try:
                keys[kid] = _to_public_key(jwk)
            except Exception as exc:
                log.warning("jwks.key_skipped", kid=kid, error=str(exc))

        if keys:
            self._keys = keys
            self._fetched_at = time.monotonic()
            log.info("jwks.refreshed", url=self.url, key_count=len(keys))

    async def get_key(self, kid: str) -> Any:
        now = time.monotonic()
        expired = (now - self._fetched_at) > CACHE_TTL_SECONDS

        if not self._keys or expired:
            async with self._lock:
                # Re-check: another coroutine may have refreshed while we waited.
                if not self._keys or (time.monotonic() - self._fetched_at) > CACHE_TTL_SECONDS:
                    await self._fetch()

        key = self._keys.get(kid)
        if key is not None:
            return key

        # Unknown kid — likely a rotation. Refetch once, rate-limited.
        async with self._lock:
            if (time.monotonic() - self._fetched_at) > MIN_REFETCH_INTERVAL_SECONDS:
                log.info("jwks.unknown_kid_refetch", kid=kid)
                await self._fetch()

        key = self._keys.get(kid)
        if key is None:
            raise AuthenticationError("Token was signed with an unrecognised key")
        return key


_cache: JWKSCache | None = None


def get_jwks_cache(url: str) -> JWKSCache:
    global _cache
    if _cache is None or _cache.url != url:
        _cache = JWKSCache(url=url)
    return _cache


def reset_cache() -> None:
    """Test hook."""
    global _cache
    _cache = None

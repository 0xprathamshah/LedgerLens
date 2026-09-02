"""AES-GCM encryption for secrets at rest (PROJECT.md §9, §10).

Used for QuickBooks OAuth access/refresh tokens. Ciphertext format is
`v1:<base64url(nonce||ciphertext||tag)>` — the version prefix lets us rotate the
scheme later without guessing at how an existing row was encrypted.
"""

from __future__ import annotations

import base64
import os
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.config import settings

_VERSION = "v1"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class DecryptionError(RuntimeError):
    """Raised when ciphertext cannot be authenticated — wrong key or tampering."""


def generate_key() -> str:
    """Generate a fresh urlsafe-base64 AES-256 key for ENCRYPTION_KEY."""
    return base64.urlsafe_b64encode(secrets.token_bytes(_KEY_BYTES)).decode()


def _load_key() -> bytes:
    raw = settings.encryption_key or os.environ.get("ENCRYPTION_KEY", "")
    if not raw:
        raise RuntimeError(
            "ENCRYPTION_KEY is not set. Generate one with: python tools/generate_key.py"
        )
    try:
        key = base64.urlsafe_b64decode(raw)
    except Exception as exc:
        raise RuntimeError("ENCRYPTION_KEY is not valid urlsafe base64") from exc
    if len(key) != _KEY_BYTES:
        raise RuntimeError(f"ENCRYPTION_KEY must decode to {_KEY_BYTES} bytes, got {len(key)}")
    return key


def encrypt(plaintext: str, *, aad: str | None = None) -> str:
    """Encrypt a secret. `aad` binds the ciphertext to a context (e.g. the realm_id),
    so a token row copied to a different realm fails to decrypt."""
    aesgcm = AESGCM(_load_key())
    nonce = os.urandom(_NONCE_BYTES)
    ct = aesgcm.encrypt(nonce, plaintext.encode(), aad.encode() if aad else None)
    return f"{_VERSION}:{base64.urlsafe_b64encode(nonce + ct).decode()}"


def decrypt(token: str, *, aad: str | None = None) -> str:
    if not token or ":" not in token:
        raise DecryptionError("Malformed ciphertext")
    version, _, payload = token.partition(":")
    if version != _VERSION:
        raise DecryptionError(f"Unsupported ciphertext version {version!r}")
    try:
        blob = base64.urlsafe_b64decode(payload)
        nonce, ct = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
        return AESGCM(_load_key()).decrypt(nonce, ct, aad.encode() if aad else None).decode()
    except InvalidTag as exc:
        raise DecryptionError("Authentication failed — wrong key or tampered ciphertext") from exc
    except DecryptionError:
        raise
    except Exception as exc:
        raise DecryptionError("Could not decrypt value") from exc

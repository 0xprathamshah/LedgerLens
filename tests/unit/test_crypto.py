"""Encryption tests (PROJECT.md §9, §10)."""

from __future__ import annotations

import pytest

from app.core import crypto
from app.core.crypto import DecryptionError


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch):
    key = crypto.generate_key()
    monkeypatch.setattr(crypto.settings, "encryption_key", key, raising=False)
    return key


class TestRoundTrip:
    def test_encrypt_decrypt(self) -> None:
        secret = "refresh-token-abc123"
        assert crypto.decrypt(crypto.encrypt(secret)) == secret

    def test_ciphertext_is_not_plaintext(self) -> None:
        assert "refresh-token" not in crypto.encrypt("refresh-token-abc123")

    def test_nonce_makes_ciphertexts_unique(self) -> None:
        """Identical plaintext must not produce identical ciphertext, or an
        observer can tell that two realms share a token."""
        assert crypto.encrypt("same") != crypto.encrypt("same")

    def test_versioned_prefix(self) -> None:
        assert crypto.encrypt("x").startswith("v1:")


class TestAAD:
    def test_aad_round_trip(self) -> None:
        token = crypto.encrypt("secret", aad="realm-123")
        assert crypto.decrypt(token, aad="realm-123") == "secret"

    def test_wrong_aad_fails(self) -> None:
        """A token row copied to a different realm must not decrypt."""
        token = crypto.encrypt("secret", aad="realm-123")
        with pytest.raises(DecryptionError):
            crypto.decrypt(token, aad="realm-999")

    def test_missing_aad_fails(self) -> None:
        token = crypto.encrypt("secret", aad="realm-123")
        with pytest.raises(DecryptionError):
            crypto.decrypt(token)


class TestTampering:
    def test_modified_ciphertext_is_rejected(self) -> None:
        token = crypto.encrypt("secret")
        body = list(token[3:])
        body[10] = "A" if body[10] != "A" else "B"
        with pytest.raises(DecryptionError, match="Authentication failed"):
            crypto.decrypt("v1:" + "".join(body))

    def test_wrong_key_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        token = crypto.encrypt("secret")
        monkeypatch.setattr(crypto.settings, "encryption_key", crypto.generate_key())
        with pytest.raises(DecryptionError):
            crypto.decrypt(token)

    @pytest.mark.parametrize("bad", ["", "garbage", "v2:abc", "v1:!!!"])
    def test_malformed_input(self, bad: str) -> None:
        with pytest.raises(DecryptionError):
            crypto.decrypt(bad)


class TestKeyGeneration:
    def test_keys_are_unique_and_valid(self) -> None:
        assert crypto.generate_key() != crypto.generate_key()

    def test_bad_key_length_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import base64

        monkeypatch.setattr(
            crypto.settings, "encryption_key", base64.urlsafe_b64encode(b"tooshort").decode()
        )
        with pytest.raises(RuntimeError, match="32 bytes"):
            crypto.encrypt("x")

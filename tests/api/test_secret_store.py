"""Unit tests for `api.secret_store` (Phase 2 / T1 — encrypted-at-rest secrets).

Covers:
- `is_enabled()` False without a key, True with one.
- `encrypt()` raises `SecretStoreUnavailable` when no key is configured;
  encrypt → decrypt roundtrip when one is.
- `decrypt()` returns None on missing key, malformed key, tampered ciphertext.
- File-based key (`PRELUDE_SECRET_KEY_FILE`) is honored as a fallback.

Notes:
- Each test scrubs both env vars first so the autouse `_isolate_env` from
  conftest does not leak a real operator key in.
- `monkeypatch.setenv` is local to a single test — keys never escape.
"""
from __future__ import annotations

import logging

import pytest
from cryptography.fernet import Fernet

from api import secret_store
from api.secret_store import SecretStoreUnavailable


pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_secret_env(monkeypatch):
    """Make sure no inherited PRELUDE_SECRET_KEY* leaks into a test.
    Also opt-out of the lifespan dev-key auto-gen (these tests verify
    the no-key 503 path)."""
    monkeypatch.delenv("PRELUDE_SECRET_KEY", raising=False)
    monkeypatch.delenv("PRELUDE_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("PRELUDE_TEST_DISABLE_SECRET_AUTOGEN", "1")
    yield


# ---------------------------------------------------------------------------
# is_enabled() — no key → False; valid key → True; bad key → False (fail-closed)
# ---------------------------------------------------------------------------

def test_is_enabled_false_without_key():
    assert secret_store.is_enabled() is False


def test_is_enabled_true_with_env_key(monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    assert secret_store.is_enabled() is True


def test_is_enabled_false_with_malformed_key(monkeypatch, caplog):
    # Fail-closed: a malformed key MUST NOT enable the store. The module
    # should log loudly but the key value itself MUST NOT appear in logs.
    monkeypatch.setenv("PRELUDE_SECRET_KEY", "not-a-real-base64-fernet-key")
    with caplog.at_level(logging.ERROR, logger="api.secret_store"):
        assert secret_store.is_enabled() is False
    # The bad key value must NEVER appear in the log output.
    joined = " ".join(r.message for r in caplog.records)
    assert "not-a-real-base64-fernet-key" not in joined


# ---------------------------------------------------------------------------
# encrypt() / decrypt() roundtrip
# ---------------------------------------------------------------------------

def test_encrypt_raises_without_key():
    with pytest.raises(SecretStoreUnavailable):
        secret_store.encrypt("hunter2")


def test_encrypt_decrypt_roundtrip(monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    plaintext = "ghp_pretendThisIsATokenWith_unicodé_éé"
    ct = secret_store.encrypt(plaintext)
    assert isinstance(ct, bytes)
    # Defense: ciphertext is NOT the plaintext, nor a trivial encoding.
    assert plaintext.encode("utf-8") not in ct
    assert secret_store.decrypt(ct) == plaintext


def test_decrypt_returns_none_when_disabled():
    # No key configured at all → decrypt is a no-op (returns None) rather
    # than raising. Callers treat None as "no usable secret".
    assert secret_store.decrypt(b"anything") is None


def test_decrypt_returns_none_on_garbage(monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    assert secret_store.decrypt(b"not-a-real-fernet-token") is None


def test_decrypt_returns_none_on_tampered_ciphertext(monkeypatch):
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    ct = bytearray(secret_store.encrypt("hello"))
    # Flip a byte in the middle to corrupt the HMAC.
    mid = len(ct) // 2
    ct[mid] ^= 0xFF
    assert secret_store.decrypt(bytes(ct)) is None


def test_decrypt_returns_none_for_other_keys_ciphertext(monkeypatch):
    """Ciphertext encrypted under key A must NOT decrypt under key B."""
    key_a = Fernet.generate_key().decode()
    key_b = Fernet.generate_key().decode()
    monkeypatch.setenv("PRELUDE_SECRET_KEY", key_a)
    ct = secret_store.encrypt("hello")
    monkeypatch.setenv("PRELUDE_SECRET_KEY", key_b)
    assert secret_store.decrypt(ct) is None


# ---------------------------------------------------------------------------
# PRELUDE_SECRET_KEY_FILE fallback
# ---------------------------------------------------------------------------

def test_key_loaded_from_file(monkeypatch, tmp_path):
    key = Fernet.generate_key().decode()
    key_path = tmp_path / "fernet.key"
    # Echo style: trailing newline is allowed (the loader .strip()s).
    key_path.write_text(key + "\n", encoding="utf-8")
    monkeypatch.setenv("PRELUDE_SECRET_KEY_FILE", str(key_path))

    assert secret_store.is_enabled() is True
    ct = secret_store.encrypt("hello")
    assert secret_store.decrypt(ct) == "hello"


def test_env_key_takes_precedence_over_file(monkeypatch, tmp_path):
    """Both env var and file present → env wins. Ciphertext from env-key
    must NOT decrypt with the file-key alone."""
    env_key = Fernet.generate_key().decode()
    file_key = Fernet.generate_key().decode()
    key_path = tmp_path / "fernet.key"
    key_path.write_text(file_key, encoding="utf-8")

    monkeypatch.setenv("PRELUDE_SECRET_KEY", env_key)
    monkeypatch.setenv("PRELUDE_SECRET_KEY_FILE", str(key_path))
    ct = secret_store.encrypt("hello")

    # Now drop env-only → only the file-key is present → must NOT decrypt
    # ciphertext that was created under the env-key.
    monkeypatch.delenv("PRELUDE_SECRET_KEY", raising=False)
    assert secret_store.decrypt(ct) is None


def test_missing_key_file_is_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv(
        "PRELUDE_SECRET_KEY_FILE", str(tmp_path / "does-not-exist.key"),
    )
    assert secret_store.is_enabled() is False

"""Encrypted-at-rest secret store for repository credentials (Phase 2 / T1).

Why: tokens previously landed in `jobs.db` `params` JSON in plaintext (T1
leak) and travelled in the browser URL (T3, fixed in Phase 1). This module
gives us a single place to PUT a token at onboarding and GET it back at
clone time, with the secret stored only as ciphertext.

Design (deliberate, portable — runs in Docker/Linux, not Mac-specific):
- Symmetric authenticated encryption via Fernet (AES-128 in CBC + HMAC-SHA256).
- Master key supplied at deploy time via env `PRELUDE_SECRET_KEY` (base64
  Fernet key) OR file path `PRELUDE_SECRET_KEY_FILE` (file contents = the
  same base64 key). The key MUST live outside the repo and the wiki cache.
- **Fail-closed:** if no key is configured, the store is *unavailable*:
  `is_enabled()` is False, `put_secret` raises, and the API endpoint
  rejects token storage with a clear 503. Tokens then have to be re-entered
  per request — never plaintext-persisted.
- Ciphertext only. The DB row stores the raw Fernet token; rotating the key
  rotates effective re-encryption (out of scope here — flag-only rotation).
- Storage is keyed by `(repo_key, name)`. `name` is currently always 'token'
  but is left generic for future secrets (api keys, etc.).

Helper for generating a key (operator action, not at runtime):

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""
from __future__ import annotations

import logging
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


logger = logging.getLogger(__name__)


class SecretStoreUnavailable(RuntimeError):
    """Raised when callers try to write a secret but no encryption key is
    configured. By design: we never silently fall back to plaintext."""


def _load_key() -> Optional[bytes]:
    """Return the configured Fernet key bytes, or None if not configured.

    Precedence: env var `PRELUDE_SECRET_KEY` first, then a mounted secret
    file at `PRELUDE_SECRET_KEY_FILE`. Both should contain the base64 key
    string (44 chars including the trailing '='). Trailing whitespace is
    stripped — friendly for `echo "..." > /run/secrets/...`.
    """
    raw = os.environ.get("PRELUDE_SECRET_KEY")
    if raw:
        return raw.strip().encode("utf-8")
    path = os.environ.get("PRELUDE_SECRET_KEY_FILE")
    if path and os.path.isfile(path):
        try:
            with open(path, "rb") as f:
                data = f.read().strip()
            return data or None
        except OSError as e:
            logger.warning(f"could not read PRELUDE_SECRET_KEY_FILE: {e}")
    return None


def ensure_dev_key_persisted() -> Optional[str]:
    """Lifespan helper: if no PRELUDE_SECRET_KEY env or file is
    configured, auto-generate a key at `~/.prelude/secret.key` and
    point PRELUDE_SECRET_KEY_FILE at it. Returns the file path on
    success, or None if no auto-gen was needed / possible.

    Production dev users get encrypted token storage without setting
    any env. Unit tests that specifically verify the "no key
    configured → 503" path can opt out by setting
    `PRELUDE_TEST_DISABLE_SECRET_AUTOGEN=1`.
    """
    if os.environ.get("PRELUDE_TEST_DISABLE_SECRET_AUTOGEN") == "1":
        return None
    if os.environ.get("PRELUDE_SECRET_KEY"):
        return None
    path = os.environ.get("PRELUDE_SECRET_KEY_FILE")
    if path and os.path.isfile(path):
        return None
    # No env, no pre-mounted file → generate one under ~/.prelude.
    try:
        from api.wiki_storage import get_prelude_root

        prelude_dir = get_prelude_root()
        os.makedirs(prelude_dir, exist_ok=True)
        dev_path = os.path.join(prelude_dir, "secret.key")
        if not os.path.isfile(dev_path):
            new_key = Fernet.generate_key()
            fd = os.open(
                dev_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            with os.fdopen(fd, "wb") as f:
                f.write(new_key)
            logger.info(
                f"secret_store: auto-generated dev key at {dev_path} "
                "(set PRELUDE_SECRET_KEY in env for production)"
            )
        # Point the env at it so _load_key picks it up on subsequent calls.
        os.environ["PRELUDE_SECRET_KEY_FILE"] = dev_path
        return dev_path
    except (OSError, FileExistsError) as e:
        logger.warning(f"secret_store: could not auto-generate dev key: {e}")
        return None


def _get_fernet() -> Optional[Fernet]:
    key = _load_key()
    if not key:
        return None
    try:
        return Fernet(key)
    except (ValueError, TypeError) as e:
        # Malformed key — treat as unavailable, log loudly (but never echo
        # the key itself).
        logger.error(
            f"PRELUDE_SECRET_KEY is not a valid Fernet key: {type(e).__name__}; "
            f"secret store will be DISABLED (fail-closed)"
        )
        return None


def is_enabled() -> bool:
    """True iff a usable encryption key is configured."""
    return _get_fernet() is not None


def encrypt(plaintext: str) -> bytes:
    """Encrypt and return ciphertext bytes. Raises SecretStoreUnavailable
    if no key is configured (fail-closed — never plaintext-persist)."""
    f = _get_fernet()
    if f is None:
        raise SecretStoreUnavailable(
            "PRELUDE_SECRET_KEY (or PRELUDE_SECRET_KEY_FILE) is not configured. "
            "Set one at deploy time to enable encrypted token storage."
        )
    return f.encrypt(plaintext.encode("utf-8"))


def decrypt(ciphertext: bytes) -> Optional[str]:
    """Decrypt ciphertext and return plaintext. Returns None on any
    failure (missing key, key rotated, tampered token) — callers must
    treat None as "no usable secret" rather than crashing."""
    f = _get_fernet()
    if f is None:
        return None
    try:
        return f.decrypt(ciphertext).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as e:
        logger.warning(f"secret decrypt failed: {type(e).__name__}")
        return None

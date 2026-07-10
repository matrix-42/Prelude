"""Claude OAuth token health probe + age clock (token-expiry design, the
Claude addendum). REMINDER-ONLY: updating the credential happens in the
Jenkins credential / env file, never through the app.

Three signals, no exact expiry available (empirically verified: the setup
token is opaque, the CLI keychain expiry belongs to a different short-lived
session token, and no introspection endpoint exists):

1. Validity probe — one request to an Anthropic OAuth endpoint with the
   token. STRICT three-value classification (codex R2 guardrails):
     - HTTP 401 with an `authentication_error` body → INVALID (expired or
       revoked; red banner)
     - HTTP 403 with an Anthropic `permission_error` body → VALID
       (authenticated, insufficient scope — the normal shape for a
       setup-token; costs no LLM quota)
     - anything else (429/5xx/proxy 403/404/timeout) → UNKNOWN + probe_error
       (never a red banner off network noise)
2. Age clock — sha256 fingerprint of the token + first-seen timestamp,
   persisted in the jobs.db settings-ish table. Setup tokens lasting ~1 year
   is an UNVERIFIED assumption / observed convention (no official docs) —
   the UI wording must say "by convention" when warning at 11 months.
3. (Elsewhere) auth-failure classification of `claude -p` job errors.

HARD RULES (danger zone D8): never raises; bounded by PROBE_TIMEOUT_SECONDS;
the nightly caller treats any outcome as informational. This module never
falls back to a paid `claude -p` call on its own — that fallback is a
manually-triggered / deploy-time check only (codex R2 finding 4).
"""
from __future__ import annotations

import hashlib
import json
import logging
import urllib.error
import urllib.request
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 5
PROBE_URL = "https://api.anthropic.com/api/oauth/profile"

# state values
VALID = "valid"
INVALID = "invalid"
UNKNOWN = "unknown"


def token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def probe_claude_token(token: Optional[str]) -> Tuple[str, Optional[str]]:
    """Return (state, detail). See module docstring for the classification.
    Never raises."""
    if not token:
        return UNKNOWN, "no token configured"
    req = urllib.request.Request(
        PROBE_URL,
        headers={"Authorization": f"Bearer {token}",
                 "anthropic-beta": "oauth-2025-04-20",
                 "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS):
            # A 2xx would mean the token has broader scopes than expected —
            # it authenticated, which is all we need to know.
            return VALID, None
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read(4096))
            etype = (body.get("error") or {}).get("type", "")
        except Exception:  # noqa: BLE001
            etype = ""
        if e.code == 401 and etype == "authentication_error":
            return INVALID, "authentication_error (expired or revoked)"
        if e.code == 403 and etype == "permission_error":
            return VALID, None
        return UNKNOWN, f"http {e.code} {etype or 'unparseable'}"
    except Exception as e:  # noqa: BLE001
        return UNKNOWN, f"{type(e).__name__}"

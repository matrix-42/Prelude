"""Exact rate-limit reset probe (header-primary retry_at source).

WHY: when the subscription hits a rate wall, the `claude -p` CLI reports it as
HUMAN-READABLE text ("You've hit your weekly limit · resets Jul 26, 12am ...").
wiki_llm parses that text with regexes — but the wording is not a contract:
live prod capture 2026-07-22 showed the common weekly phrasing
(`resets <Month> <Day>, <time>`, no weekday) matching NO regex shape, so the
job fell back to a +24h retry hint — 66.6h earlier than the true Sunday reset
(3 futile retries + a wrong "reset at" in the UI).

The API itself states the exact reset moment: every /v1/messages response —
including 429s (verified live against a hard-walled account) — carries
`anthropic-ratelimit-unified-*` headers with per-window utilization, status,
and reset epochs. One max_tokens:1 probe (~10 tokens) reads them.

Header names are UNDOCUMENTED/internal (empirically stable, not a contract),
hence the layering in wiki_llm: this probe is the PRIMARY source for retry_at;
the regex text parser remains as the fail-open FALLBACK whenever this returns
None. Never let a probe failure break rate-limit classification.

HARD RULES (mirrors claude_token_probe.py):
- never raises; one attempt; bounded by PROBE_TIMEOUT_SECONDS;
- explicit token only (no keychain scraping — if the CLI authenticated some
  other way, we simply fall back to text parsing);
- STRICT validation, fail-open: reset is used ONLY when the account is
  actually walled right now (unified-status == "rejected") AND the binding
  window's claim maps to a known reset header AND the epoch is sane
  (in the future, within the sanity cap). Anything else → (None, reason);
- kill-switch: PRELUDE_RESET_PROBE_DISABLED=1 (set autouse in tests).
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SECONDS = 5
PROBE_URL = "https://api.anthropic.com/v1/messages"
# Cheapest real completion; the unified headers are account-level. The failed
# call's model is passed through when known (some plans meter big models in a
# separate weekly bucket).
DEFAULT_PROBE_MODEL = "claude-haiku-4-5-20251001"
SANITY_CAP_DAYS = 8          # weekly windows reset ≤7d out; +1 slack

# The binding window ("representative claim") → its reset header. STRICT:
# an unknown claim falls back to text parsing rather than guessing.
_CLAIM_RESET_HEADER = {
    "five_hour": "anthropic-ratelimit-unified-5h-reset",
    "seven_day": "anthropic-ratelimit-unified-7d-reset",
}

# Coalescing cache: several jobs can hit the same wall in one scheduler cycle;
# one probe answers all of them. Keyed per (token fingerprint, resolved model)
# — limits are per-account, but some plans meter big models in separate weekly
# buckets (codex CR-002) — with a short TTL.
_CACHE_TTL_SECONDS = 60
_cache: dict = {}


def _fingerprint(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _resolve_probe_model(model: Optional[str]) -> str:
    """Raw /v1/messages needs a CONCRETE model id — the CLI aliases wiki_llm
    passes ("sonnet"/"opus"/"haiku", its cli_model default is "sonnet") are
    resolved by the CLI, not the API; sending one would 400 and silently
    defeat the probe on the COMMON path (codex CR-001). Concrete ids pass
    through so plans with model-specific weekly buckets are probed against
    the right bucket; aliases/unknowns downgrade to the default probe model —
    account-level five_hour/seven_day claims (the only ones the strict map
    trusts) are model-independent, so the verdict stays correct."""
    if model and model.startswith("claude-"):
        return model
    return DEFAULT_PROBE_MODEL


def probe_reset_at(
    token: Optional[str],
    model: Optional[str] = None,
    margin_seconds: int = 300,
    now: Optional[datetime] = None,
) -> Tuple[Optional[datetime], str]:
    """Return (retry_at_utc, detail). retry_at includes the safety margin.

    (None, reason) on ANY doubt — caller falls back to text parsing.
    Never raises. Detail strings are for logs only (no tokens, no header
    dumps).
    """
    if os.environ.get("PRELUDE_RESET_PROBE_DISABLED") == "1":
        return None, "disabled"
    if not token:
        return None, "no token available to probe with"
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)

    probe_model = _resolve_probe_model(model)
    # Cache key includes the RESOLVED model (codex CR-002): plans with
    # model-specific weekly buckets get distinct verdicts per bucket, and a
    # cached None from one model cannot suppress another model's probe.
    key = (_fingerprint(token), probe_model)
    cached = _cache.get(key)
    if cached is not None:
        fetched_mono, result = cached
        # Freshness AND validity (codex CR-003): near the boundary a cached
        # retry_at can pass while the entry is still <TTL old — returning a
        # PAST retry_at would promote the job immediately into the same wall.
        if time.monotonic() - fetched_mono < _CACHE_TTL_SECONDS and (
                result is None or result > now_utc):
            return result, "coalesced (cached probe <60s old)"

    body = json.dumps({
        "model": probe_model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "hi"}],
    }).encode("utf-8")
    req = urllib.request.Request(
        PROBE_URL, data=body, method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        })
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT_SECONDS) as resp:
            headers, status = resp.headers, resp.status
    except urllib.error.HTTPError as e:
        # 429 IS the expected shape on a walled account — and it carries the
        # same unified headers (verified live 2026-07-22).
        headers, status = e.headers, e.code
    except Exception as e:  # noqa: BLE001 — hard fail-open rule
        return None, f"probe request failed: {type(e).__name__}"
    latency_ms = int((time.monotonic() - t0) * 1000)

    got, reason = _reset_from_headers(headers, now_utc, margin_seconds)
    # Cache the outcome either way — a walled account answers identically for
    # every job that hits it this minute; a non-walled verdict is equally
    # reusable (prevents N text-misclassified jobs from firing N probes).
    _cache[key] = (time.monotonic(), got)
    logger.info(
        f"rate-limit reset probe: http={status} latency={latency_ms}ms "
        f"verdict={'reset@' + got.isoformat() if got else 'fallback'} ({reason})"
    )
    return got, reason


def _reset_from_headers(headers, now_utc: datetime,
                        margin_seconds: int) -> Tuple[Optional[datetime], str]:
    """STRICT header → retry_at mapping. Split out for direct unit testing."""
    def h(name: str) -> Optional[str]:
        v = headers.get(name)
        return v.strip() if isinstance(v, str) and v.strip() else None

    status = h("anthropic-ratelimit-unified-status")
    if status != "rejected":
        # Not actually walled right now (allowed / allowed_warning / absent).
        # The CLI failure we are classifying was then NOT a hard unified-limit
        # wall (could be 529/overload, a transient, or a stale message) — do
        # not invent a reset time for it.
        return None, f"unified-status={status or 'absent'} (not rejected)"
    claim = h("anthropic-ratelimit-unified-representative-claim")
    reset_header = _CLAIM_RESET_HEADER.get(claim or "")
    if reset_header is None:
        return None, f"unknown representative-claim={claim!r}"
    raw = h(reset_header)
    if raw is None:
        return None, f"{reset_header} header absent"
    try:
        reset_utc = datetime.fromtimestamp(int(raw), tz=timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None, f"malformed reset epoch {raw!r}"
    if reset_utc <= now_utc:
        return None, f"reset epoch {reset_utc.isoformat()} not in the future"
    if reset_utc > now_utc + timedelta(days=SANITY_CAP_DAYS):
        return None, f"reset epoch {reset_utc.isoformat()} beyond sanity cap"
    return reset_utc + timedelta(seconds=margin_seconds), f"claim={claim}"

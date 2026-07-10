"""Danger zone D8 tests (token-expiry design, Claude addendum): strict
three-value probe classification, age-clock fingerprint semantics, and the
fail-open nightly hook that never falls back to a paid call."""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.request

import pytest

from api import claude_token_probe as ctp
from api.job_store import JobStore

pytestmark = pytest.mark.unit


def _http_error(code: int, body: dict):
    return urllib.error.HTTPError(
        "https://x", code, "err", {}, io.BytesIO(json.dumps(body).encode()))


def test_401_authentication_error_is_invalid(monkeypatch):
    def boom(req, timeout):
        raise _http_error(401, {"error": {"type": "authentication_error"}})
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    state, detail = ctp.probe_claude_token("tok")
    assert state == ctp.INVALID and "expired or revoked" in detail


def test_403_permission_error_is_valid(monkeypatch):
    def boom(req, timeout):
        raise _http_error(403, {"error": {"type": "permission_error"}})
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    assert ctp.probe_claude_token("tok") == (ctp.VALID, None)


@pytest.mark.parametrize("exc", [
    _http_error(429, {"error": {"type": "rate_limit_error"}}),
    _http_error(403, {"html": "proxy block page"}),        # non-Anthropic 403
    _http_error(404, {}),
    _http_error(500, {"error": {"type": "api_error"}}),
    TimeoutError("t"),
])
def test_everything_else_is_unknown_never_red(monkeypatch, exc):
    def boom(req, timeout):
        raise exc
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    state, detail = ctp.probe_claude_token("tok")
    assert state == ctp.UNKNOWN and detail


def test_no_token_is_unknown():
    assert ctp.probe_claude_token(None)[0] == ctp.UNKNOWN
    assert ctp.probe_claude_token("")[0] == ctp.UNKNOWN


async def test_fingerprint_change_resets_age_clock(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    await store.record_claude_token_probe("fp1", "valid", None, "t1")
    await store.record_claude_token_probe("fp1", "valid", None, "t2")
    s = await store.get_claude_token_state()
    assert s["first_seen_at"] == "t1"          # same token: age preserved
    assert s["last_probed_at"] == "t2"
    await store.record_claude_token_probe("fp2", "valid", None, "t3")
    s = await store.get_claude_token_state()
    assert s["first_seen_at"] == "t3"          # rotated: clock resets


async def test_nightly_hook_fail_open_and_no_paid_fallback(tmp_path, monkeypatch):
    """D8: drive the REAL handler hook — an exploding probe (or a store
    missing the record method) must not raise, and the hook must never
    invoke the paid LLM path no matter what."""
    import api.jobs.faq_maintenance as fm
    import api.claude_token_probe as probe_mod

    monkeypatch.delenv("PRELUDE_TOKEN_PROBE_DISABLED", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-under-test")

    paid = []
    import api.wiki_llm as wl
    monkeypatch.setattr(wl, "call_llm",
                        lambda *a, **k: paid.append(1) or "")

    # Case 1: probe explodes → swallowed.
    monkeypatch.setattr(probe_mod, "probe_claude_token",
                        lambda _t: (_ for _ in ()).throw(RuntimeError("kaboom")))
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    await fm._claude_token_health_probe(store, "j-1")      # must not raise
    assert await store.get_claude_token_state() is None

    # Case 2: store lacks the method entirely (fake-store shape) → swallowed.
    monkeypatch.setattr(probe_mod, "probe_claude_token",
                        lambda _t: ("valid", None))
    class _Bare:  # no record_claude_token_probe
        pass
    await fm._claude_token_health_probe(_Bare(), "j-2")    # must not raise

    # Case 3: healthy path records.
    await fm._claude_token_health_probe(store, "j-3")
    st = await store.get_claude_token_state()
    assert st["last_state"] == "valid"
    assert paid == []                                      # never a paid call

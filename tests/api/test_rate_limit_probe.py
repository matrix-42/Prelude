"""rate_limit_probe — header-primary retry_at source (wiki_llm fallback wiring).

Pins the STRICT header→reset mapping (fail-open on any doubt), the probe's
never-raise + kill-switch + coalescing contracts, and the wiki_llm layering:
header verdict wins; any probe None falls back to the CLI-text parse.

Header fixtures mirror the LIVE captures of 2026-07-22 (a hard-walled
weekly account answering 429, and a healthy account answering 200).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from api import rate_limit_probe
from api.rate_limit_probe import _reset_from_headers, probe_reset_at

pytestmark = pytest.mark.unit

NOW = datetime(2026, 7, 22, 12, 0, tzinfo=timezone.utc)
MARGIN = 300

# Live 429 capture (old token, weekly-walled): epochs = Jul 26 00:00 PDT (7d)
# and a 5h boundary. Values verbatim from the capture.
EPOCH_7D = 1785049200
EPOCH_5H = 1784740800


def walled_headers(**over):
    h = {
        "anthropic-ratelimit-unified-status": "rejected",
        "anthropic-ratelimit-unified-5h-status": "allowed",
        "anthropic-ratelimit-unified-5h-reset": str(EPOCH_5H),
        "anthropic-ratelimit-unified-5h-utilization": "0.0",
        "anthropic-ratelimit-unified-7d-status": "rejected",
        "anthropic-ratelimit-unified-7d-reset": str(EPOCH_7D),
        "anthropic-ratelimit-unified-7d-utilization": "1.0",
        "anthropic-ratelimit-unified-representative-claim": "seven_day",
    }
    h.update(over)
    return h


# NOW must precede the epochs for future/cap validation to make sense.
assert NOW < datetime.fromtimestamp(EPOCH_7D, tz=timezone.utc)


# ---- _reset_from_headers: strict mapping ------------------------------------

def test_weekly_wall_maps_to_7d_reset_plus_margin():
    got, why = _reset_from_headers(walled_headers(), NOW, MARGIN)
    assert got == datetime.fromtimestamp(EPOCH_7D, tz=timezone.utc) \
        + timedelta(seconds=MARGIN)
    assert "seven_day" in why

def test_five_hour_claim_maps_to_5h_reset():
    h = walled_headers(**{
        "anthropic-ratelimit-unified-representative-claim": "five_hour"})
    now = datetime.fromtimestamp(EPOCH_5H, tz=timezone.utc) - timedelta(hours=1)
    got, _ = _reset_from_headers(h, now, MARGIN)
    assert got == datetime.fromtimestamp(EPOCH_5H, tz=timezone.utc) \
        + timedelta(seconds=MARGIN)

@pytest.mark.parametrize("status", ["allowed", "allowed_warning", None])
def test_not_rejected_refuses(status):
    # The account is not actually walled → the CLI failure being classified
    # was NOT a hard unified wall (529/overload/misclassification) → never
    # invent a reset for it.
    over = {"anthropic-ratelimit-unified-status": status} if status else {}
    h = walled_headers(**over)
    if status is None:
        del h["anthropic-ratelimit-unified-status"]
    got, why = _reset_from_headers(h, NOW, MARGIN)
    assert got is None and "not rejected" in why

def test_unknown_claim_refuses():
    h = walled_headers(**{
        "anthropic-ratelimit-unified-representative-claim": "monthly_spend"})
    got, why = _reset_from_headers(h, NOW, MARGIN)
    assert got is None and "unknown representative-claim" in why

def test_missing_reset_header_refuses():
    h = walled_headers()
    del h["anthropic-ratelimit-unified-7d-reset"]
    got, why = _reset_from_headers(h, NOW, MARGIN)
    assert got is None and "absent" in why

def test_malformed_epoch_refuses():
    h = walled_headers(**{"anthropic-ratelimit-unified-7d-reset": "soon"})
    got, why = _reset_from_headers(h, NOW, MARGIN)
    assert got is None and "malformed" in why

def test_past_epoch_refuses():
    late = datetime.fromtimestamp(EPOCH_7D, tz=timezone.utc) + timedelta(hours=1)
    got, why = _reset_from_headers(walled_headers(), late, MARGIN)
    assert got is None and "not in the future" in why

def test_beyond_sanity_cap_refuses():
    early = datetime.fromtimestamp(EPOCH_7D, tz=timezone.utc) \
        - timedelta(days=rate_limit_probe.SANITY_CAP_DAYS, hours=1)
    got, why = _reset_from_headers(walled_headers(), early, MARGIN)
    assert got is None and "sanity cap" in why


# ---- probe_reset_at: never-raise / kill-switch / coalescing -----------------

@pytest.fixture(autouse=True)
def _fresh_cache():
    rate_limit_probe._cache.clear()
    yield
    rate_limit_probe._cache.clear()


def test_kill_switch(monkeypatch):
    monkeypatch.setenv("PRELUDE_RESET_PROBE_DISABLED", "1")
    got, why = probe_reset_at("tok-x")
    assert got is None and why == "disabled"

def test_no_token_fails_open(monkeypatch):
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    got, why = probe_reset_at(None)
    assert got is None and "no token" in why

def test_network_error_fails_open(monkeypatch):
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    def boom(*a, **kw):
        raise OSError("no route")
    monkeypatch.setattr(rate_limit_probe.urllib.request, "urlopen", boom)
    got, why = probe_reset_at("tok-x", now=NOW)
    assert got is None and "OSError" in why

def _fake_urlopen_429(headers, calls):
    import urllib.error
    def fake(req, timeout=None):
        calls.append(req)
        raise urllib.error.HTTPError(
            req.full_url, 429, "Too Many Requests", headers, None)
    return fake

class _HdrDict(dict):
    """urllib exposes headers with .get — a dict satisfies the probe."""

def test_429_carries_headers_and_is_used(monkeypatch):
    # The critical live-verified behavior: a HARD-WALLED account answers 429
    # AND that 429 carries the unified headers — the probe must read them
    # from the HTTPError, not treat 429 as a failure.
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(walled_headers()), calls))
    got, why = probe_reset_at("tok-x", now=NOW)
    assert got == datetime.fromtimestamp(EPOCH_7D, tz=timezone.utc) \
        + timedelta(seconds=300)
    assert len(calls) == 1

def test_coalescing_one_probe_serves_the_burst(monkeypatch):
    # Several jobs hitting the same wall within the TTL share one probe.
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(walled_headers()), calls))
    first, _ = probe_reset_at("tok-x", now=NOW)
    second, why = probe_reset_at("tok-x", now=NOW)
    assert first == second and len(calls) == 1
    assert "coalesced" in why

def test_distinct_tokens_probe_separately(monkeypatch):
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(walled_headers()), calls))
    probe_reset_at("tok-a", now=NOW)
    probe_reset_at("tok-b", now=NOW)
    assert len(calls) == 2


# ---- codex CR-001/002/003 regressions ---------------------------------------

def _request_model(req) -> str:
    import json as _json
    return _json.loads(req.data.decode("utf-8"))["model"]

def test_cli_alias_model_downgrades_to_default(monkeypatch):
    # CR-001: "sonnet" is a CLI alias, not a raw-API model id — the request
    # must carry the concrete default, never the alias.
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(walled_headers()), calls))
    got, _ = probe_reset_at("tok-x", model="sonnet", now=NOW)
    assert got is not None
    assert _request_model(calls[0]) == rate_limit_probe.DEFAULT_PROBE_MODEL

def test_concrete_model_passes_through(monkeypatch):
    # CR-001: a concrete id must reach the API unchanged (model-specific
    # weekly buckets probe the right bucket).
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(walled_headers()), calls))
    probe_reset_at("tok-x", model="claude-opus-4-8", now=NOW)
    assert _request_model(calls[0]) == "claude-opus-4-8"

def test_cache_is_per_model(monkeypatch):
    # CR-002: same token, different resolved models → separate probes; one
    # model's cached verdict must not answer for another bucket.
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(walled_headers()), calls))
    probe_reset_at("tok-x", model="claude-opus-4-8", now=NOW)
    probe_reset_at("tok-x", model="claude-sonnet-5", now=NOW)
    assert len(calls) == 2

def test_stale_cached_reset_reprobes(monkeypatch):
    # CR-003: a cached retry_at that has already PASSED must not be served
    # from the cache (it would promote the job straight back into the wall);
    # the probe must re-fire instead.
    monkeypatch.delenv("PRELUDE_RESET_PROBE_DISABLED", raising=False)
    calls = []
    near = walled_headers(**{
        "anthropic-ratelimit-unified-7d-reset":
            str(int(NOW.timestamp()) + 10)})   # resets 10s from NOW
    monkeypatch.setattr(
        rate_limit_probe.urllib.request, "urlopen",
        _fake_urlopen_429(_HdrDict(near), calls))
    first, _ = probe_reset_at("tok-x", margin_seconds=0, now=NOW)
    assert first is not None and len(calls) == 1
    # 30s later (< cache TTL) the cached reset is in the past → reprobe.
    later = NOW + timedelta(seconds=30)
    second, why = probe_reset_at("tok-x", margin_seconds=0, now=later)
    assert len(calls) == 2
    assert "coalesced" not in why


# ---- wiki_llm layering: header primary, text fallback -----------------------
# real_llm opts out of the autouse disarmed-LLM fixture so the REAL call_llm
# classification path runs against a stubbed Popen (pattern of
# test_wiki_llm_silent_exit.py).

WALL_STDOUT = ('{"type":"result","subtype":"success","is_error":true,'
               '"api_error_status":429,"result":"You\'ve hit your weekly '
               'limit · resets Jul 26, 12am (America/Los_Angeles)"}')


class _WallPopen:
    def __init__(self, *a, **kw):
        self.returncode = 0
    def poll(self):
        return self.returncode
    def terminate(self): pass
    def kill(self): pass
    def wait(self, timeout=None): return self.returncode
    def communicate(self, input=None, timeout=None):
        return (WALL_STDOUT, "")


@pytest.mark.real_llm
async def test_header_verdict_wins_over_text(monkeypatch):
    from api import wiki_llm
    from api.job_model import RateLimitError
    monkeypatch.setattr("subprocess.Popen", _WallPopen)
    probed = NOW + timedelta(days=3, seconds=300)
    monkeypatch.setattr(
        rate_limit_probe, "probe_reset_at",
        lambda *a, **kw: (probed, "claim=seven_day"))
    with pytest.raises(RateLimitError) as ei:
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")
    assert ei.value.retry_at == probed

@pytest.mark.real_llm
async def test_probe_none_falls_back_to_text_parse(monkeypatch):
    from api import wiki_llm
    from api.job_model import RateLimitError
    monkeypatch.setattr("subprocess.Popen", _WallPopen)
    monkeypatch.setattr(
        rate_limit_probe, "probe_reset_at",
        lambda *a, **kw: (None, "disabled"))
    with pytest.raises(RateLimitError) as ei:
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")
    # Fallback = the TEXT parse of "resets Jul 26, 12am" (or, once that date
    # has passed relative to the wall message, the 24h weekly hint) — either
    # way a non-None retry_at proves the fallback layer engaged.
    assert ei.value.retry_at is not None

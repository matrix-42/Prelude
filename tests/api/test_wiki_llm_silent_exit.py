"""Regression: Claude Code CLI silent exit-1 must classify as RateLimitError.

Bug history (user-reported, 2026-04-30): a long acme_mvn run hit
the Claude subscription quota wall. The CLI returned exit 1 with empty
stdout and empty stderr — no rate-limit text to match against
RATE_LIMIT_SIGNALS. The code raised RuntimeError, the orchestrator
treated it as a generic failure, and the auto-resume infrastructure
(RATE_LIMITED → PENDING after retry_at) never engaged. 9 modules x
13-30 pages each all "failed", but the parent PreludeJob still
marked COMPLETED with 0 pages on disk.

Fix:
- call_llm now reads BOTH stdout and stderr for the error message.
- When BOTH streams are empty on exit ≠ 0, classify as RateLimitError
  (likely quota wall) so the executor's existing auto-resume kicks in.
- The text-pattern path still works for any future CLI version that
  writes a useful error message.
"""
from __future__ import annotations

import pytest

# `unit` for marker compliance; `real_llm` opts out of conftest's autouse
# `_disarmed_llm` fixture so we can exercise the real call_llm against a
# stubbed Popen (the autouse `subprocess.Popen` stub is still in effect
# via monkeypatch in each test).
pytestmark = [pytest.mark.unit, pytest.mark.real_llm]


async def test_silent_exit_1_classified_as_rate_limit(monkeypatch):
    """Both stdout and stderr empty on exit 1 → RateLimitError."""
    from api import wiki_llm
    from api.job_model import RateLimitError

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 1
        def poll(self):
            return self.returncode  # already finished
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            return ("", "")  # silent — both streams empty

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RateLimitError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )
    assert "silent CLI exit" in str(exc_info.value).lower() or \
           "quota" in str(exc_info.value).lower()


async def test_stdout_with_rate_limit_text_classified(monkeypatch):
    """Some CLI versions write the rate-limit message to stdout, not
    stderr. The classifier must check both."""
    from api import wiki_llm
    from api.job_model import RateLimitError

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 1
        def poll(self):
            return self.returncode  # already finished
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            return ("Error: quota exceeded for this subscription", "")

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RateLimitError):
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )


async def test_stderr_with_rate_limit_text_still_classified(monkeypatch):
    """Existing behavior preserved: rate-limit text in stderr."""
    from api import wiki_llm
    from api.job_model import RateLimitError

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 1
        def poll(self):
            return self.returncode  # already finished
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            return ("", "HTTP 429 too many requests")

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RateLimitError):
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )


async def test_claude_cli_hit_your_limit_text_classified(monkeypatch):
    """Real text observed from Claude Code CLI on 5h-window rate-limit:
       'You've hit your limit · resets 1:40am (America/Los_Angeles)'
    Must be classified as RateLimitError, not RuntimeError. Earlier
    pattern list missed this because it checked for 'usage limit' /
    'quota exceeded' but not 'your limit' / 'hit your limit'."""
    from api import wiki_llm
    from api.job_model import RateLimitError

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 1
        def poll(self): return self.returncode
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            return (
                "You've hit your limit · resets 1:40am (America/Los_Angeles)",
                "",
            )

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RateLimitError):
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )


@pytest.mark.slow  # ~5.0s: real wiki_llm subprocess exercising the non-silent-failure path
async def test_non_silent_unknown_failure_still_runtime_error(monkeypatch):
    """A real diagnostic error (not silent, not rate-limit) should still
    raise RuntimeError after retries — we don't want to mask actual bugs
    behind the rate-limit fallback."""
    from api import wiki_llm

    call_count = {"n": 0}

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 1
        def poll(self):
            return self.returncode  # already finished
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            call_count["n"] += 1
            return ("", "FATAL: bad config option --xyz")

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RuntimeError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )
    assert "bad config" in str(exc_info.value)
    # MAX_RETRIES=2 in wiki_llm; both attempts ran.
    assert call_count["n"] == 2


_API_500_JSON = (
    '{"type":"result","subtype":"success","is_error":true,'
    '"api_error_status":500,"duration_ms":5452,'
    '"result":"API Error: 500 Internal server error. This is a '
    'server-side issue, usually temporary."}'
)


async def test_5xx_exit1_classified_as_retryable(monkeypatch):
    """Transient API 5xx on exit 1 → RetryableError (executor backs off and
    auto-retries) instead of RuntimeError (terminal FAIL + manual retry).
    Regression: f5d3de90 failed on a 500 after 34/107 pages, 2026-05-16."""
    from api import wiki_llm
    from api.job_model import RetryableError

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(wiki_llm.asyncio, "sleep", _noop)

    call_count = {"n": 0}

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 1
        def poll(self): return self.returncode
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            call_count["n"] += 1
            return (_API_500_JSON, "")

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RetryableError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )
    assert "transient server error" in str(exc_info.value).lower()
    assert call_count["n"] == 2  # both local attempts ran, then RetryableError


async def test_5xx_envelope_exit0_classified_as_retryable(monkeypatch):
    """Exit 0 but is_error=true with a 5xx in the JSON envelope must NOT be
    written into the wiki as page content — classify as RetryableError."""
    from api import wiki_llm
    from api.job_model import RetryableError

    async def _noop(*a, **k):
        return None
    monkeypatch.setattr(wiki_llm.asyncio, "sleep", _noop)

    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = 0
        def poll(self): return self.returncode
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            return (_API_500_JSON, "")

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    with pytest.raises(RetryableError):
        await wiki_llm.call_llm(
            provider="claude-code-subscription",
            model="sonnet",
            prompt="anything",
        )


# ---------------------------------------------------------------------------
# Reset-time propagation (plan-mandated, codex CR-008): both call_llm raise
# sites must carry the PARSED retry_at, not None.
# ---------------------------------------------------------------------------

_RATE_LIMIT_429_JSON = (
    '{"type":"result","subtype":"success","is_error":true,'
    '"api_error_status":429,"duration_ms":1192,'
    '"result":"You\'ve hit your session limit · resets 8:30pm '
    '(America/Los_Angeles)"}'
)


def _fake_popen(returncode, stdout, stderr=""):
    class _FakePopen:
        def __init__(self, *a, **kw):
            self.returncode = returncode
        def poll(self): return self.returncode
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return self.returncode
        def communicate(self, input=None, timeout=None):
            return (stdout, stderr)
    return _FakePopen


async def test_exit1_rate_limit_carries_parsed_retry_at(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from api import wiki_llm
    from api.job_model import RateLimitError

    monkeypatch.setattr(
        "subprocess.Popen", _fake_popen(1, _RATE_LIMIT_429_JSON))
    with pytest.raises(RateLimitError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")
    ra = exc_info.value.retry_at
    assert ra is not None
    assert ra.tzinfo == timezone.utc
    now = datetime.now(timezone.utc)
    assert now < ra < now + timedelta(hours=26)


async def test_exit0_strict_rate_limit_carries_parsed_retry_at(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from api import wiki_llm
    from api.job_model import RateLimitError

    monkeypatch.setattr("subprocess.Popen", _fake_popen(
        0, "You've hit your limit · resets 1:40am (America/Los_Angeles)"))
    with pytest.raises(RateLimitError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")
    ra = exc_info.value.retry_at
    assert ra is not None and ra.tzinfo == timezone.utc
    now = datetime.now(timezone.utc)
    assert now < ra < now + timedelta(hours=26)


async def test_weekly_without_clock_classified_with_24h_hint(monkeypatch):
    """codex CR-001: 'weekly' interrupts the contiguous 'your limit' signals,
    so weekly-specific signals must classify it; parse fails → 24h hint."""
    from datetime import datetime, timedelta, timezone
    from api import wiki_llm
    from api.job_model import RateLimitError

    monkeypatch.setattr("subprocess.Popen", _fake_popen(
        1, "You've hit your weekly limit. Try again later."))
    with pytest.raises(RateLimitError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")
    ra = exc_info.value.retry_at
    assert ra is not None
    now = datetime.now(timezone.utc)
    assert now + timedelta(hours=23) < ra < now + timedelta(hours=25)


async def test_prose_about_weekly_limits_not_misclassified(monkeypatch):
    """codex CR-009: strict signals scan legitimate exit-0 CONTENT — generic
    phrases like 'weekly limit' must not classify real pages as rate-limited."""
    from api import wiki_llm

    prose = ("# Quotas\n\nThe weekly limit is 100 requests per account. "
             "Aim to hit your weekly goals early.\n" + "x" * 200)
    monkeypatch.setattr("subprocess.Popen", _fake_popen(0, prose))
    got = await wiki_llm.call_llm(
        provider="claude-code-subscription", model="sonnet", prompt="x")
    assert got == prose


@pytest.mark.parametrize("phrase", [
    "You've hit your weekly limit",
    "You've hit your monthly spend limit",
])
async def test_successful_content_quoting_exact_limit_phrases_returned(
        monkeypatch, phrase):
    """Branch risk review (BLOCKING): a wiki page QUOTING the exact CLI limit
    phrase must NOT classify as rate-limited — that would pause the provider
    globally off legitimate content. The phrases live in the BROAD list only;
    the strict list (which scans successful stdout) excludes them."""
    from api import wiki_llm

    page = f"# Billing docs\n\nWhen {phrase} appears, wait.\n" + "y" * 300
    monkeypatch.setattr("subprocess.Popen", _fake_popen(0, page))
    got = await wiki_llm.call_llm(
        provider="claude-code-subscription", model="sonnet", prompt="x")
    assert got == page


@pytest.mark.parametrize("phrase", [
    "You've hit your weekly limit. Try later.",
    "You've hit your monthly spend limit · raise it at claude.ai",
])
async def test_exit0_error_envelope_with_limit_phrases_classified(
        monkeypatch, phrase):
    """Counterpart: the SAME phrases inside an exit-0 is_error JSON envelope
    (CLI error output, not content) MUST classify as rate-limited."""
    import json as _json
    from api import wiki_llm
    from api.job_model import RateLimitError

    envelope = _json.dumps({
        "type": "result", "subtype": "success", "is_error": True,
        "api_error_status": 429, "result": phrase,
    })
    monkeypatch.setattr("subprocess.Popen", _fake_popen(0, envelope))
    with pytest.raises(RateLimitError):
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")


async def test_monthly_spend_limit_classified_with_24h_hint(monkeypatch):
    """Real wall text captured live 2026-07-17: monthly spend cap carries no
    resets time; must classify as rate-limit (not FAILED) with a ~24h hint."""
    from datetime import datetime, timedelta, timezone
    from api import wiki_llm
    from api.job_model import RateLimitError

    monkeypatch.setattr("subprocess.Popen", _fake_popen(
        1, "You've hit your monthly spend limit · raise it at "
           "claude.ai/settings/usage"))
    with pytest.raises(RateLimitError) as exc_info:
        await wiki_llm.call_llm(
            provider="claude-code-subscription", model="sonnet", prompt="x")
    ra = exc_info.value.retry_at
    assert ra is not None
    now = datetime.now(timezone.utc)
    assert now + timedelta(hours=23) < ra < now + timedelta(hours=25)

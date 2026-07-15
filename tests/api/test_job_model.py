"""Unit tests for api.job_model.

Pure data-class / helper coverage. No I/O.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from api.job_model import (
    ACTIVE_STATUSES,
    GENERATE_WIKI_RELEVANT,
    IdempotencyConflict,
    JobProgress,
    JobStatus,
    JobType,
    Priority,
    PreludeJob,
    RateLimitError,
    RetryableError,
    StepRecord,
    TERMINAL_STATUSES,
    TriggerType,
    VALID_TRANSITIONS,
    filter_params,
    make_repo_key,
    now_aware,
    params_hash,
    parse_repo_key,
)


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

def test_now_aware_is_timezone_aware():
    ts = now_aware()
    assert ts.tzinfo is not None


def test_now_aware_uses_prelude_timezone(monkeypatch):
    monkeypatch.setenv("PRELUDE_TIMEZONE", "America/Los_Angeles")
    ts = now_aware()
    assert ts.tzinfo is not None
    # The offset for LA is either -07:00 or -08:00, never zero.
    assert ts.utcoffset() != timezone.utc.utcoffset(datetime.now())


# ---------------------------------------------------------------------------
# Repo key
# ---------------------------------------------------------------------------

def test_make_and_parse_repo_key_roundtrip():
    from api.job_model import branch_id
    key = make_repo_key("local", "alice", "myrepo", "en", "main")
    assert key == f"local__alice__myrepo__{branch_id('main')}__en"
    assert parse_repo_key(key) == ("local", "alice", "myrepo", "en")


def test_parse_repo_key_with_underscores_in_name():
    # Real owner/repo names can contain underscores. The 5-part shape's
    # b-<hex> branch_id discriminator keeps owner/repo/language correct.
    from api.job_model import branch_id
    bid = branch_id("main")
    key = f"local__my_owner__some_repo__{bid}__en"
    assert parse_repo_key(key) == ("local", "my_owner", "some_repo", "en")


def test_parse_repo_key_rejects_malformed():
    with pytest.raises(ValueError):
        parse_repo_key("only__three__parts")


# NOTE: parse_repo_key's legacy-4-part rejection is owned by
# test_repo_key_branch_aware.py::test_parse_repo_key_rejects_legacy_4part, now
# parameterized over BOTH the local + github poles (test-arch P3 duplicate
# consolidation). Removed the single-pole copy here; no pole lost.


# ---------------------------------------------------------------------------
# params_hash
# ---------------------------------------------------------------------------

def test_params_hash_stable_across_key_order():
    a = params_hash(JobType.GENERATE_WIKI, {
        "owner": "x", "repo": "y", "repo_type": "local",
        "language": "en", "local_path": "/p",
        "provider": "claude-code-subscription",
    })
    b = params_hash(JobType.GENERATE_WIKI, {
        "provider": "claude-code-subscription",
        "local_path": "/p", "language": "en",
        "repo_type": "local", "repo": "y", "owner": "x",
    })
    assert a == b


def test_params_hash_changes_when_relevant_param_changes():
    base = {
        "owner": "x", "repo": "y", "repo_type": "local",
        "language": "en", "local_path": "/p",
        "provider": "claude-code-subscription",
        "custom_guidance": None,
    }
    h1 = params_hash(JobType.GENERATE_WIKI, base)
    h2 = params_hash(JobType.GENERATE_WIKI,
                     {**base, "custom_guidance": "focus on auth"})
    assert h1 != h2


def test_params_hash_ignores_irrelevant_keys():
    base = {
        "owner": "x", "repo": "y", "repo_type": "local",
        "language": "en", "local_path": "/p",
        "provider": "claude-code-subscription",
    }
    h1 = params_hash(JobType.GENERATE_WIKI, base)
    # repo_url is cosmetic when local_path is set — must not change the hash.
    h2 = params_hash(JobType.GENERATE_WIKI, {**base, "repo_url": "https://..."})
    assert h1 == h2


def test_filter_params_preserves_order_independence():
    p = {"local_path": "/p", "repo": "y", "owner": "x", "extra_field": "ignored"}
    filtered = filter_params(JobType.GENERATE_WIKI, p)
    assert "extra_field" not in filtered
    assert "local_path" in filtered
    assert list(filtered.keys()) == sorted(filtered.keys())


def test_filter_params_unknown_job_type_keeps_all():
    # Defensive default so a future job type without an explicit allowlist
    # doesn't silently drop fields.
    class _Fake:
        pass
    fake = _Fake()  # noqa
    filtered = filter_params(fake, {"a": 1, "b": 2})  # type: ignore
    assert filtered == {"a": 1, "b": 2}


# ---------------------------------------------------------------------------
# Enums and transition table
# ---------------------------------------------------------------------------

def test_status_set_partitions():
    assert ACTIVE_STATUSES.isdisjoint(TERMINAL_STATUSES)
    assert ACTIVE_STATUSES | TERMINAL_STATUSES == set(JobStatus)


def test_priority_ordering():
    # URGENT must beat NORMAL in queue-ordering (smaller = sooner).
    assert Priority.URGENT < Priority.HIGH < Priority.NORMAL


def test_valid_transitions_no_self_loops():
    for src, dst in VALID_TRANSITIONS:
        assert src is not dst, f"self-loop allowed: {src}"


def test_valid_transitions_only_from_active_states():
    for src, _dst in VALID_TRANSITIONS:
        assert src in ACTIVE_STATUSES, f"{src} should not be a transition source"


def test_terminal_states_have_no_outgoing_transitions():
    for src, _dst in VALID_TRANSITIONS:
        assert src not in TERMINAL_STATUSES


def test_running_to_pending_is_allowed_for_retryable_path():
    assert (JobStatus.RUNNING, JobStatus.PENDING) in VALID_TRANSITIONS


def test_pending_to_pending_is_not_allowed():
    # The retry/backoff path uses retry_at on PENDING, not a self-transition.
    assert (JobStatus.PENDING, JobStatus.PENDING) not in VALID_TRANSITIONS


# ---------------------------------------------------------------------------
# JobProgress
# ---------------------------------------------------------------------------

def test_progress_pct_zero_when_no_steps():
    assert JobProgress().pct == 0.0


def test_progress_pct_division():
    p = JobProgress(steps_total=4, steps_done=1)
    assert p.pct == 0.25


def test_progress_roundtrip_json():
    p = JobProgress(
        steps_total=8, steps_done=3, current_step="generating pages",
        step_log=[StepRecord(step="fetch", status="completed",
                             started_at="2026-04-29T00:00:00+00:00",
                             duration_s=0.5)],
        pages_total=10, pages_completed=4, pages_done=["a", "b"],
    )
    raw = p.to_json()
    back = JobProgress.from_json(raw)
    assert back.steps_total == 8
    assert back.steps_done == 3
    assert back.current_step == "generating pages"
    assert back.pages_done == ["a", "b"]
    assert back.step_log[0].step == "fetch"
    assert back.step_log[0].duration_s == 0.5


def test_progress_from_json_handles_empty():
    assert JobProgress.from_json("").pct == 0.0
    assert JobProgress.from_json(None).steps_total == 0


# ---------------------------------------------------------------------------
# PreludeJob
# ---------------------------------------------------------------------------

def _job(**overrides):
    base = dict(
        job_id="j-1",
        job_type=JobType.GENERATE_WIKI,
        repo_key="local__x__y__en",
        params_hash="h" * 64,
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        status=JobStatus.PENDING,
        provider="claude-code-subscription",
    )
    base.update(overrides)
    return PreludeJob(**base)


def test_job_params_dict_defaults_to_empty():
    assert _job().params_dict() == {}


def test_job_params_dict_parses_json():
    job = _job(params=json.dumps({"owner": "x"}))
    assert job.params_dict() == {"owner": "x"}


def test_job_progress_obj_defaults():
    obj = _job().progress_obj()
    assert obj.steps_total == 0
    assert obj.pct == 0.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

def test_idempotency_conflict_carries_payload():
    e = IdempotencyConflict(existing_job_id="j-7",
                            existing_params={"custom_guidance": "old"})
    assert e.existing_job_id == "j-7"
    assert e.existing_params == {"custom_guidance": "old"}
    assert "j-7" in str(e)


def test_rate_limit_error_attributes():
    e = RateLimitError(retry_at=None, scope="provider",
                       provider="claude-code-subscription",
                       message="overloaded")
    assert e.scope == "provider"
    assert e.provider == "claude-code-subscription"
    assert e.retry_at is None


def test_retryable_error_is_distinct():
    # A handler must be able to distinguish transient retry from rate limit.
    assert not issubclass(RetryableError, RateLimitError)
    assert not issubclass(RateLimitError, RetryableError)


# ---------------------------------------------------------------------------
# Sanity on the canonical "relevant" set
# ---------------------------------------------------------------------------

def test_generate_wiki_relevant_contains_expected():
    expected = {
        "owner", "repo", "repo_type", "language", "local_path",
        "provider", "model",
        "excluded_dirs", "custom_guidance",
    }
    assert expected.issubset(GENERATE_WIKI_RELEVANT)
    # repo_url must NOT be in the relevant set.
    assert "repo_url" not in GENERATE_WIKI_RELEVANT
    assert "token" not in GENERATE_WIKI_RELEVANT

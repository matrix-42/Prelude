"""Tests for api.job_store.

Async API tests + state-machine fuzz. No HTTP, no LLM. Each test gets a tmp
SQLite path via the autouse env-isolation fixture in conftest.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from api.job_model import (
    IdempotencyConflict,
    InvalidTransitionError,
    JobProgress,
    JobStatus,
    JobType,
    PoisonPillError,
    Priority,
    RateLimitError,
    TriggerType,
    VALID_TRANSITIONS,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore, POISON_PILL_CAP, RETRY_MAX


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Schema / startup
# ---------------------------------------------------------------------------

async def test_construction_creates_db(store, db_path):
    assert db_path.exists()


async def test_reconcile_on_empty_db_does_nothing(store):
    await store.reconcile_on_startup()  # must not raise


# ---------------------------------------------------------------------------
# create_job + idempotency
# ---------------------------------------------------------------------------

async def test_create_job_inserts_row(store):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    assert job.job_id
    assert job.status == JobStatus.PENDING
    assert job.params_hash
    assert job.created_at  # non-empty ISO


async def test_create_job_same_params_returns_existing(store):
    a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    b = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    assert a.job_id == b.job_id
    listed = await store.list_jobs(repo_key=REPO)
    assert len(listed) == 1


async def test_create_job_different_params_raises_conflict(store):
    a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    with pytest.raises(IdempotencyConflict) as ei:
        await store.create_job(
            job_type=JobType.GENERATE_WIKI, repo_key=REPO,
            trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
            provider=PROVIDER,
            params={**PARAMS, "custom_guidance": "focus on auth"},
        )
    assert ei.value.existing_job_id == a.job_id
    assert "custom_guidance" not in ei.value.existing_params or \
           ei.value.existing_params.get("custom_guidance") in (None, "")


async def test_create_job_cosmetic_param_not_a_conflict(store):
    a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    # repo_url is excluded from the relevant set → same hash → 200 same id.
    b = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER,
        params={**PARAMS, "repo_url": "https://example.com/whatever"},
    )
    assert a.job_id == b.job_id


async def test_create_job_after_terminal_creates_new(store):
    a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(a.job_id, JobStatus.RUNNING)
    await store.transition(a.job_id, JobStatus.COMPLETED)
    b = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    assert b.job_id != a.job_id


# ---------------------------------------------------------------------------
# transition: state machine
# ---------------------------------------------------------------------------

async def _new_job(store, **overrides):
    return await store.create_job(
        job_type=overrides.get("job_type", JobType.GENERATE_WIKI),
        repo_key=overrides.get("repo_key", REPO),
        trigger=TriggerType.MANUAL,
        priority=Priority.NORMAL,
        provider=PROVIDER,
        params={**PARAMS, **overrides.get("params_override", {})},
    )


async def test_transition_pending_to_running(store):
    job = await _new_job(store)
    out = await store.transition(job.job_id, JobStatus.RUNNING)
    assert out.status == JobStatus.RUNNING


async def test_transition_running_to_completed_sets_completed_at(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    out = await store.transition(job.job_id, JobStatus.COMPLETED)
    assert out.status == JobStatus.COMPLETED
    assert out.completed_at is not None


async def test_transition_to_rate_limited_requires_resume_context(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    with pytest.raises(ValueError):
        await store.transition(job.job_id, JobStatus.RATE_LIMITED,
                               retry_at=now_aware() + timedelta(hours=1))


async def test_transition_running_to_rate_limited_with_context(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    out = await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={"current_module": "x", "pages_done": []},
        retry_at=now_aware() + timedelta(hours=1),
    )
    assert out.status == JobStatus.RATE_LIMITED
    assert out.resume_context is not None
    assert json.loads(out.resume_context)["current_module"] == "x"


async def test_transition_running_to_pending_requires_retry_at(store):
    """RetryableError path must supply retry_at, otherwise dequeue hot-loops."""
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    with pytest.raises(ValueError):
        await store.transition(job.job_id, JobStatus.PENDING)


async def test_transition_running_to_pending_with_retry_at_increments_retry_count(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    out = await store.transition(
        job.job_id, JobStatus.PENDING,
        retry_at=now_aware() + timedelta(seconds=5),
    )
    assert out.status == JobStatus.PENDING
    assert out.retry_count == 1


async def test_invalid_transition_raises(store):
    job = await _new_job(store)
    # PENDING → COMPLETED is illegal.
    with pytest.raises(InvalidTransitionError):
        await store.transition(job.job_id, JobStatus.COMPLETED)


@pytest.mark.parametrize("src,dst", sorted(VALID_TRANSITIONS,
                                           key=lambda x: (x[0].value, x[1].value)))
async def test_valid_transitions_table(store, src, dst):
    """Smoke: every (src, dst) in VALID_TRANSITIONS should be reachable.

    We construct a job, drive it to `src`, then attempt the transition.
    """
    job = await _new_job(store)
    # Drive to src.
    if src == JobStatus.RUNNING:
        await store.transition(job.job_id, JobStatus.RUNNING)
    elif src == JobStatus.RATE_LIMITED:
        await store.transition(job.job_id, JobStatus.RUNNING)
        await store.transition(
            job.job_id, JobStatus.RATE_LIMITED,
            resume_context={}, retry_at=now_aware() + timedelta(hours=1),
        )
    # PENDING is the initial state; nothing to do.

    kwargs: dict = {}
    if dst == JobStatus.RATE_LIMITED:
        kwargs.update(resume_context={},
                      retry_at=now_aware() + timedelta(hours=1))
    if dst == JobStatus.PENDING and src == JobStatus.RUNNING:
        kwargs.update(retry_at=now_aware() + timedelta(seconds=5))

    out = await store.transition(job.job_id, dst, **kwargs)
    assert out.status == dst


# ---------------------------------------------------------------------------
# transition: poison-pill + retry-max routing
# ---------------------------------------------------------------------------

async def test_poison_pill_routes_to_failed(store):
    job = await _new_job(store)
    # POISON_PILL_CAP requeues are allowed; the (CAP+1)-th re-enqueue fails.
    for _ in range(POISON_PILL_CAP):
        await store.transition(job.job_id, JobStatus.RUNNING)
        await store.transition(
            job.job_id, JobStatus.RATE_LIMITED,
            resume_context={}, retry_at=now_aware() + timedelta(hours=1),
        )
        await store.transition(job.job_id, JobStatus.PENDING)

    # One more cycle: this will trip the cap.
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() + timedelta(hours=1),
    )
    with pytest.raises(PoisonPillError):
        await store.transition(job.job_id, JobStatus.PENDING)
    final = await store.get_job(job.job_id)
    assert final.status == JobStatus.FAILED
    assert final.error == "poison_pill"
    # Live-experiment finding D1 (2026-07-16): the reroute must PERSIST the
    # bumped strike count — the row used to keep its pre-reroute value,
    # hiding how many strikes the job actually accrued.
    assert final.requeue_count == POISON_PILL_CAP + 1


async def test_retry_at_persisted_as_utc(store):
    """retry_at is compared lexicographically in SQL, so every stored value
    must share one offset: persistence canonicalizes to UTC regardless of
    the producer's zone (parsed reset times are UTC, fallbacks system-tz)."""
    from datetime import timezone as _tz, timedelta as _td
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    local_dt = now_aware() + _td(hours=2)   # aware, system tz (may be -07:00)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED, resume_context={},
        retry_at=local_dt,
    )
    from datetime import datetime as _dt
    refreshed = await store.get_job(job.job_id)
    assert refreshed.retry_at is not None
    stored = refreshed.retry_at
    stored_dt = _dt.fromisoformat(stored) if isinstance(stored, str) else stored
    assert stored_dt.utcoffset() == _td(0)            # stored as UTC offset
    assert stored_dt == local_dt.astimezone(_tz.utc)  # same instant


async def test_legacy_offset_retry_at_normalized_on_open(store):
    """codex CR-005: rows written by the pre-UTC code carry a system-tz
    offset and are not lexicographically comparable with the new UTC
    strings — opening the store must rewrite them to UTC (idempotently)."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from zoneinfo import ZoneInfo as _Z
    from api.job_store import JobStore, _connect
    job = await _new_job(store)
    # Simulate a legacy write: raw offset-bearing string, future instant.
    legacy = (_dt.now(_Z("America/Los_Angeles")) + _td(hours=3)).isoformat()
    with _connect(store._db_path) as conn:
        conn.execute("UPDATE jobs SET retry_at=? WHERE job_id=?",
                     (legacy, job.job_id))
    reopened = JobStore(db_path=store._db_path)  # __init__ runs normalization
    refreshed = await reopened.get_job(job.job_id)
    stored = refreshed.retry_at
    s = stored if isinstance(stored, str) else stored.isoformat()
    assert s.endswith("+00:00")
    assert _dt.fromisoformat(s) == _dt.fromisoformat(legacy).astimezone(_tz.utc)


def test_utc_iso_sort_order_matches_chronology():
    """Property: mixed-zone producers, one string ordering — lexicographic
    sort of _utc_iso outputs equals chronological sort."""
    from datetime import datetime, timezone as _tz
    from zoneinfo import ZoneInfo as _Z
    from api.job_store import _utc_iso
    la = _Z("America/Los_Angeles")
    times = [
        datetime(2026, 7, 17, 13, 0, tzinfo=la),                # 20:00Z
        datetime(2026, 7, 17, 19, 30, tzinfo=_tz.utc),          # 19:30Z
        datetime(2026, 7, 18, 4, 0, tzinfo=_Z("Asia/Shanghai")),  # 20:00Z 17th
        datetime(2026, 7, 17, 22, 45, tzinfo=_tz.utc),          # 22:45Z
    ]
    strings = [_utc_iso(t) for t in times]
    chrono = [s for _, s in sorted(zip(times, strings), key=lambda p: p[0])]
    assert sorted(strings) == chrono


async def test_completed_clears_stale_rate_limit_error(store):
    """A job that recovers from a RATE_LIMITED episode and completes must
    not keep the episode's error string (live-experiment finding D3,
    2026-07-16: COMPLETED rows retained e.g. "overloaded")."""
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED, resume_context={},
        retry_at=now_aware() + timedelta(hours=1), error="overloaded",
    )
    assert (await store.get_job(job.job_id)).error == "overloaded"
    await store.transition(job.job_id, JobStatus.PENDING)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(job.job_id, JobStatus.COMPLETED)
    final = await store.get_job(job.job_id)
    assert final.status == JobStatus.COMPLETED
    assert final.error is None


async def test_completed_with_explicit_error_keeps_it(store):
    """Pin the clear-on-COMPLETED exception (branch risk review M6): the
    auto-clear only fires when NO error kwarg is passed. A caller completing
    a job WITH an explicit error (e.g. completed-with-warnings) must see
    that error persisted — the explicit-error branch outranks the clear."""
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.COMPLETED, error="completed with 2 short pages",
    )
    final = await store.get_job(job.job_id)
    assert final.status == JobStatus.COMPLETED
    assert final.error == "completed with 2 short pages"


async def _accumulate_requeues(store, job_id, n):
    """Drive n rate-limit requeues with NO progress in between, so
    requeue_count climbs to n (each below the cap)."""
    for _ in range(n):
        await store.transition(job_id, JobStatus.RUNNING)
        await store.transition(
            job_id, JobStatus.RATE_LIMITED,
            resume_context={}, retry_at=now_aware() + timedelta(hours=1),
        )
        await store.transition(job_id, JobStatus.PENDING)


async def test_page_progress_resets_requeue_count(store):
    """A new completed page proves the job is healthy, not a crash loop —
    update_progress clears the accumulated poison-pill strikes."""
    job = await _new_job(store)
    await _accumulate_requeues(store, job.job_id, 3)
    assert (await store.get_job(job.job_id)).requeue_count == 3

    await store.update_progress(job.job_id, JobProgress(pages_completed=1))
    assert (await store.get_job(job.job_id)).requeue_count == 0


async def test_step_progress_resets_requeue_count(store):
    """Phase progress (steps_done) also counts as forward progress — covers
    the pre-first-page phases and non-paged job types."""
    job = await _new_job(store)
    await _accumulate_requeues(store, job.job_id, 3)
    assert (await store.get_job(job.job_id)).requeue_count == 3

    await store.update_progress(job.job_id, JobProgress(steps_done=1))
    assert (await store.get_job(job.job_id)).requeue_count == 0


async def test_no_forward_progress_does_not_reset_requeue_count(store):
    """A stuck job (progress flat — same/zero pages and steps) must NOT
    reset; its strikes are preserved so it still poison-pills at the cap."""
    job = await _new_job(store)
    await _accumulate_requeues(store, job.job_id, 3)
    assert (await store.get_job(job.job_id)).requeue_count == 3

    # Non-advancing snapshot (zeros) — must be a no-op for requeue_count.
    await store.update_progress(job.job_id, JobProgress())
    assert (await store.get_job(job.job_id)).requeue_count == 3


async def test_no_progress_still_poison_pills(store):
    """Protection intact: rapid requeues with no forward progress still
    accumulate and FAIL at the cap."""
    job = await _new_job(store)
    for _ in range(POISON_PILL_CAP):
        await store.transition(job.job_id, JobStatus.RUNNING)
        await store.transition(
            job.job_id, JobStatus.RATE_LIMITED,
            resume_context={}, retry_at=now_aware() + timedelta(hours=1),
        )
        await store.transition(job.job_id, JobStatus.PENDING)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() + timedelta(hours=1),
    )
    with pytest.raises(PoisonPillError):
        await store.transition(job.job_id, JobStatus.PENDING)
    final = await store.get_job(job.job_id)
    assert final.status == JobStatus.FAILED
    assert final.error == "poison_pill"
    # Live-experiment finding D1 (2026-07-16): the reroute must PERSIST the
    # bumped strike count — the row used to keep its pre-reroute value,
    # hiding how many strikes the job actually accrued.
    assert final.requeue_count == POISON_PILL_CAP + 1


async def test_retry_max_routes_to_failed(store):
    job = await _new_job(store)
    for _ in range(RETRY_MAX):
        await store.transition(job.job_id, JobStatus.RUNNING)
        await store.transition(
            job.job_id, JobStatus.PENDING,
            retry_at=now_aware() + timedelta(seconds=5),
        )

    # One more retry trips the max — should reroute to FAILED.
    await store.transition(job.job_id, JobStatus.RUNNING)
    out = await store.transition(
        job.job_id, JobStatus.PENDING,
        retry_at=now_aware() + timedelta(seconds=5),
        error="net glitch",
    )
    assert out.status == JobStatus.FAILED
    assert out.error in ("retry_max_exceeded", "net glitch")
    # Companion to the poison-pill persistence fix: the retry-max reroute
    # must also PERSIST its bumped counter (it can regress independently).
    final = await store.get_job(job.job_id)
    assert final.retry_count == RETRY_MAX + 1


# ---------------------------------------------------------------------------
# Progress + events
# ---------------------------------------------------------------------------

async def test_update_progress_writes_snapshot_and_event(store):
    job = await _new_job(store)
    p = JobProgress(steps_total=4, steps_done=2,
                    current_step="generating", pages_total=5,
                    pages_completed=2, pages_done=["a", "b"])
    await store.update_progress(job.job_id, p)

    refreshed = await store.get_job(job.job_id)
    parsed = JobProgress.from_json(refreshed.progress)
    assert parsed.steps_done == 2
    assert parsed.pages_done == ["a", "b"]

    events = await store.list_events(job.job_id)
    kinds = [e.kind for e in events]
    assert "progress" in kinds
    # transition + progress were both written.
    assert any(e.kind == "transition" for e in events) is False
    # (No transition has happened yet for this job — only create.)


async def test_transition_emits_transition_event(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    events = await store.list_events(job.job_id)
    assert any(e.kind == "transition" for e in events)


# ---------------------------------------------------------------------------
# dequeue_next
# ---------------------------------------------------------------------------

async def test_dequeue_next_picks_pending(store):
    job = await _new_job(store)
    out = await store.dequeue_next({PROVIDER})
    assert out is not None
    assert out.job_id == job.job_id
    assert out.status == JobStatus.RUNNING


async def test_dequeue_next_nothing_returns_none(store):
    out = await store.dequeue_next({PROVIDER})
    assert out is None


async def test_dequeue_next_skips_unavailable_provider(store):
    await _new_job(store)
    await store.set_provider_unavailable(
        PROVIDER, reset_at=now_aware() + timedelta(hours=1)
    )
    available = await store.filter_providers({PROVIDER})
    out = await store.dequeue_next(available)
    assert out is None


async def test_dequeue_next_skips_pending_in_backoff(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    # Backoff to a future retry_at.
    await store.transition(
        job.job_id, JobStatus.PENDING,
        retry_at=now_aware() + timedelta(minutes=5),
    )
    out = await store.dequeue_next({PROVIDER})
    assert out is None


async def test_dequeue_next_priority_first(store):
    # Two PENDING jobs, second has URGENT priority — must come first even
    # though it was created later.
    jobA = await _new_job(store)
    # Create a *different* repo so idempotency doesn't merge them.
    jobB = await store.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("local", "bob", "another", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.URGENT,
        provider=PROVIDER, params={**PARAMS, "owner": "bob", "repo": "another"},
    )
    out = await store.dequeue_next({PROVIDER})
    assert out.job_id == jobB.job_id
    out2 = await store.dequeue_next({PROVIDER})
    assert out2.job_id == jobA.job_id


# ---------------------------------------------------------------------------
# get_due_retries
# ---------------------------------------------------------------------------

async def test_get_due_retries_includes_rate_limited(store, monkeypatch):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() - timedelta(seconds=1),
    )
    due = await store.get_due_retries()
    assert any(j.job_id == job.job_id for j in due)


async def test_get_due_retries_excludes_future(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() + timedelta(hours=1),
    )
    due = await store.get_due_retries()
    assert not any(j.job_id == job.job_id for j in due)


# ---------------------------------------------------------------------------
# reconcile_on_startup
# ---------------------------------------------------------------------------

async def test_reconcile_treats_clean_shutdown_as_resume(store):
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.mark_clean_shutdown()
    await store.reconcile_on_startup()
    out = await store.get_job(job.job_id)
    assert out.status == JobStatus.PENDING
    assert out.priority == Priority.URGENT


async def test_reconcile_rescues_running_after_unclean_shutdown(store, db_path):
    """Even without mark_clean_shutdown (hard crash, kill -9, OOM, panic),
    RUNNING jobs are rescued to PENDING URGENT — not failed. The handler's
    disk-authoritative resume picks up where it left off.
    Replaces the old "crash → FAILED" contract per user requirement:
    rescue should handle all unexpected cancel/kill/api fault.

    Reconcile runs from a FRESH JobStore reading the same DB file — the realistic
    new-process-after-crash path. (Absorbs the identical test formerly duplicated
    in test_job_executor.py, which exercised store reconciliation, not the executor;
    test-arch P3 duplicate consolidation.)"""
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    # No mark_clean_shutdown → next startup sees shutdown_clean=0.
    fresh = JobStore(db_path=str(db_path))
    await fresh.reconcile_on_startup()
    out = await fresh.get_job(job.job_id)
    assert out.status == JobStatus.PENDING
    assert out.priority == Priority.URGENT
    assert out.requeue_count == 1
    # Rescued, not failed — error should be cleared.
    assert out.error is None


async def test_reconcile_resets_shutdown_clean_to_zero(store):
    """A second reconcile in the same session sees shutdown_clean=0
    (set false at end of every reconcile) but still rescues RUNNING."""
    await store.mark_clean_shutdown()
    await store.reconcile_on_startup()
    job = await _new_job(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.reconcile_on_startup()
    out = await store.get_job(job.job_id)
    # Rescued, not failed — same rule as the unclean-shutdown case.
    assert out.status == JobStatus.PENDING
    assert out.priority == Priority.URGENT


# ---------------------------------------------------------------------------
# Schedules
# ---------------------------------------------------------------------------

async def test_upsert_schedule_creates_then_updates(store):
    s = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 1 * * 0", params={}, enabled=True,
    )
    assert s.cron == "0 1 * * 0"

    s2 = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * 0", params={}, enabled=False,
    )
    assert s2.id == s.id
    assert s2.cron == "0 2 * * 0"
    assert s2.enabled is False


async def test_get_enabled_schedules_excludes_disabled(store):
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 1 * * 0", enabled=False,
    )
    enabled = await store.get_enabled_schedules()
    assert enabled == []


async def test_mark_schedule_fired_writes_last_fired(store):
    s = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO, cron="0 1 * * 0",
    )
    fired = now_aware()
    await store.mark_schedule_fired(s.id, fired_at=fired)
    refreshed = (await store.list_schedules())[0]
    assert refreshed.last_fired is not None


# ---------------------------------------------------------------------------
# Quota
# ---------------------------------------------------------------------------

async def test_quota_default_is_available(store):
    q = await store.get_quota("foo")
    assert q.available is True


async def test_quota_set_unavailable_then_available(store):
    await store.set_provider_unavailable(
        "foo", reset_at=now_aware() + timedelta(hours=1)
    )
    q = await store.get_quota("foo")
    assert q.available is False
    assert q.reset_at is not None

    await store.set_provider_available("foo")
    q = await store.get_quota("foo")
    assert q.available is True
    assert q.reset_at is None


async def test_filter_providers_subtracts_unavailable(store):
    await store.set_provider_unavailable(
        "p1", reset_at=now_aware() + timedelta(hours=1)
    )
    out = await store.filter_providers({"p1", "p2"})
    assert out == {"p2"}


# ---------------------------------------------------------------------------
# latest_jobs_by_repo (Generating-badge listing query)
# ---------------------------------------------------------------------------

async def test_latest_jobs_by_repo_newest_per_key_and_type_filtered(store):
    """Functional contract: one entry per repo_key — the NEWEST job of the
    requested type — and other job types never bleed in."""
    repo_b = make_repo_key("local", "bob", "otherrepo", "en", "main")
    older = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    # Terminal-ize so idempotency doesn't return the same row again.
    await store.transition(older.job_id, JobStatus.RUNNING)
    await store.transition(older.job_id, JobStatus.COMPLETED)
    newer = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params={**PARAMS, "tier": "small"},
    )
    await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=repo_b,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )

    out = await store.latest_jobs_by_repo(JobType.GENERATE_WIKI)
    assert set(out) == {REPO}                    # STALE_UPDATE repo absent
    assert out[REPO].job_id == newer.job_id     # newest wins


async def test_latest_jobs_by_repo_uses_covering_index(store, db_path):
    """Branch risk review B4: this query runs on every processed-projects
    poll (20-60s per open tab). Without idx_jobs_type_repo_created SQLite
    plans `SCAN jobs` + a temp B-tree sort, so listing latency grows with
    total 180-day job history. Pin the plan (EXPLAIN QUERY PLAN on the
    verbatim query from _latest_jobs_by_repo_sync): index SEARCH, no
    full-table scan, no sort."""
    import sqlite3
    conn = sqlite3.connect(str(db_path))  # schema created by `store` fixture
    try:
        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM ("
            "    SELECT *, ROW_NUMBER() OVER ("
            "        PARTITION BY repo_key ORDER BY created_at DESC"
            "    ) AS rn"
            "    FROM jobs WHERE job_type = ?"
            ") WHERE rn = 1",
            ("GENERATE_WIKI",),
        ).fetchall()
    finally:
        conn.close()
    plan = " | ".join(str(r[-1]) for r in plan_rows)
    assert "idx_jobs_type_repo_created" in plan, plan
    assert "SCAN jobs" not in plan, plan          # never a full-table scan
    assert "USE TEMP B-TREE" not in plan, plan    # index order feeds the window

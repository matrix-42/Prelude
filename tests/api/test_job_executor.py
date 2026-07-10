"""Tests for api.job_executor.

Each test installs a fake handler in JOB_HANDLERS so the executor can run
without any real LLM or wiki I/O. We exercise _run() directly to control
timing rather than starting the full dequeue loop.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    RateLimitError,
    RetryableError,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore
from api.job_executor import (
    DEFAULT_RATE_LIMIT_DELAY_SECONDS,
    JobExecutor,
    backoff_delay,
)
from api import jobs as jobs_pkg


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


@pytest.fixture
def executor(store):
    return JobExecutor(store, candidate_providers={PROVIDER})


@pytest.fixture
def reset_handlers():
    """Snapshot + restore the global handler registry around each test."""
    snapshot = dict(jobs_pkg.JOB_HANDLERS)
    yield jobs_pkg.JOB_HANDLERS
    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


async def _new_pending(store):
    return await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )


# ---------------------------------------------------------------------------
# backoff_delay
# ---------------------------------------------------------------------------

def test_backoff_delay_grows_then_caps():
    a = backoff_delay(0).total_seconds()
    b = backoff_delay(1).total_seconds()
    c = backoff_delay(2).total_seconds()
    assert a < b < c
    # Cap at RETRY_MAX_SECONDS (default 300) + ≤10% jitter.
    assert backoff_delay(50).total_seconds() <= 300 * 1.1


def test_backoff_delay_includes_jitter():
    samples = {round(backoff_delay(0).total_seconds(), 4) for _ in range(20)}
    # Should not collapse to a single value due to jitter.
    assert len(samples) > 1


# ---------------------------------------------------------------------------
# _run dispatch paths
# ---------------------------------------------------------------------------

async def test_run_completed_path(executor, store, reset_handlers):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def ok(_job, _store):
        return None
    reset_handlers[JobType.GENERATE_WIKI] = ok

    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.COMPLETED


async def test_run_failed_path(executor, store, reset_handlers):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def boom(_job, _store):
        raise RuntimeError("kaboom")
    reset_handlers[JobType.GENERATE_WIKI] = boom

    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.FAILED
    assert refreshed.error == "kaboom"


async def test_run_rate_limited_path(executor, store, reset_handlers):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def rl(_job, s):
        await s.update_resume_context(_job.job_id,
                                      {"current_module": "m", "pages_done": []})
        raise RateLimitError(retry_at=None, scope="provider",
                             provider=PROVIDER, message="overloaded")
    reset_handlers[JobType.GENERATE_WIKI] = rl

    # Re-fetch job so its resume_context attr is current — though _run reads
    # from the DB via job.resume_dict(), which is what the store wrote above.
    # The handler called update_resume_context, so the DB row already has it.
    fresh = await store.get_job(job.job_id)
    await executor._run(fresh)

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.RATE_LIMITED
    assert refreshed.retry_at is not None
    # provider must be unavailable.
    quota = await store.get_quota(PROVIDER)
    assert quota.available is False


async def test_run_rate_limited_preserves_handler_written_resume_context(
    executor, store, reset_handlers,
):
    """Regression: the executor must not clobber a resume_context that the
    handler wrote via update_resume_context() right before raising.

    Bug history: the executor used to pass `resume_context=job.resume_dict()`,
    which read from the dequeue-time PreludeJob snapshot (always empty).
    transition() would then OVERWRITE the DB row with that stale empty
    value, silently losing the handler's checkpoint.
    """
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    canonical = {"current_module": "auth",
                 "pages_done": ["auth__page-1", "auth__page-2"],
                 "pages_pending": ["auth__page-3"]}

    async def rl(_job, s):
        await s.update_resume_context(_job.job_id, canonical)
        raise RateLimitError(retry_at=None, scope="provider",
                             provider=PROVIDER, message="overloaded")
    reset_handlers[JobType.GENERATE_WIKI] = rl

    fresh = await store.get_job(job.job_id)
    await executor._run(fresh)

    refreshed = await store.get_job(job.job_id)
    import json
    assert refreshed.status == JobStatus.RATE_LIMITED
    assert refreshed.resume_context is not None
    assert json.loads(refreshed.resume_context) == canonical


async def test_run_rate_limited_uses_default_delay_when_no_retry_at(
    executor, store, reset_handlers,
):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def rl(_job, s):
        await s.update_resume_context(_job.job_id, {})
        raise RateLimitError(retry_at=None, scope="provider",
                             provider=PROVIDER)
    reset_handlers[JobType.GENERATE_WIKI] = rl

    fresh = await store.get_job(job.job_id)
    before = now_aware()
    await executor._run(fresh)
    refreshed = await store.get_job(job.job_id)

    # retry_at must be ~1 hour from now (default).
    from datetime import datetime
    delta = (datetime.fromisoformat(refreshed.retry_at) - before).total_seconds()
    assert (DEFAULT_RATE_LIMIT_DELAY_SECONDS - 5
            <= delta
            <= DEFAULT_RATE_LIMIT_DELAY_SECONDS + 5)


async def test_run_retryable_path_sets_pending_with_retry_at(
    executor, store, reset_handlers,
):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def transient(_job, _store):
        raise RetryableError("net glitch")
    reset_handlers[JobType.GENERATE_WIKI] = transient

    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.retry_at is not None
    assert refreshed.retry_count == 1


async def test_run_system_induced_cancel_rescues_to_pending_urgent(
    executor, store, reset_handlers,
):
    """CancelledError NOT preceded by executor.cancel() is treated as
    system-induced (shutdown drain, API fault, unknown). Job is rescued
    to PENDING with URGENT priority so the next dequeue picks it up.
    Disk-authoritative resume in the handler skips already-done work."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def cancelled(_job, _store):
        raise asyncio.CancelledError()
    reset_handlers[JobType.GENERATE_WIKI] = cancelled

    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT
    assert refreshed.trigger == TriggerType.RETRY


async def test_run_user_cancelled_marks_terminal(
    executor, store, reset_handlers,
):
    """When executor.cancel() marks the job as user-cancelled BEFORE the
    CancelledError fires, the run-loop transitions to terminal CANCELLED
    instead of rescuing."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def cancelled(_job, _store):
        raise asyncio.CancelledError()
    reset_handlers[JobType.GENERATE_WIKI] = cancelled

    # Simulate executor.cancel() having flagged this job before _run
    # catches the CancelledError.
    executor._user_cancelled.add(job.job_id)

    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.CANCELLED
    # Set is consumed so a future cancel for the same id starts fresh.
    assert job.job_id not in executor._user_cancelled


async def test_run_completed_clears_provider_unavailable(
    executor, store, reset_handlers,
):
    """A successful job marks the provider available again."""
    await store.set_provider_unavailable(
        PROVIDER, reset_at=now_aware() + timedelta(hours=1),
    )
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def ok(_job, _store):
        return None
    reset_handlers[JobType.GENERATE_WIKI] = ok

    await executor._run(job)
    quota = await store.get_quota(PROVIDER)
    assert quota.available is True


# ---------------------------------------------------------------------------
# Per-provider lock
# ---------------------------------------------------------------------------

async def test_provider_lock_serializes_llm_jobs(
    executor, store, reset_handlers,
):
    # Two jobs for the same provider should not run concurrently.
    job_a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    # Different repo so idempotency doesn't collide.
    job_b = await store.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("local", "bob", "another", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER,
        params={**PARAMS, "owner": "bob", "repo": "another"},
    )
    await store.transition(job_a.job_id, JobStatus.RUNNING)
    await store.transition(job_b.job_id, JobStatus.RUNNING)

    timeline: list[str] = []

    async def slow(_job, _store):
        timeline.append(f"start:{_job.job_id}")
        await asyncio.sleep(0.05)
        timeline.append(f"end:{_job.job_id}")
    reset_handlers[JobType.GENERATE_WIKI] = slow

    fresh_a = await store.get_job(job_a.job_id)
    fresh_b = await store.get_job(job_b.job_id)
    await asyncio.gather(
        executor._run_with_provider_lock(fresh_a),
        executor._run_with_provider_lock(fresh_b),
    )

    # The lock must produce a strictly serialized timeline:
    # start:X, end:X, start:Y, end:Y — never start:X, start:Y.
    assert timeline[0].startswith("start:")
    assert timeline[1].startswith("end:")
    assert timeline[2].startswith("start:")
    assert timeline[3].startswith("end:")


# ---------------------------------------------------------------------------
# cancel()
# ---------------------------------------------------------------------------

async def test_cancel_pending_job(executor, store):
    job = await _new_pending(store)
    ok = await executor.cancel(job.job_id)
    assert ok
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.CANCELLED


async def test_cancel_unknown_returns_false(executor):
    ok = await executor.cancel("does-not-exist")
    assert ok is False


async def test_cancel_running_task_cancels_it(executor, store, reset_handlers):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def slow(_job, _store):
        await asyncio.sleep(10)  # too long; will be cancelled
    reset_handlers[JobType.GENERATE_WIKI] = slow

    fresh = await store.get_job(job.job_id)
    executor._spawn(fresh)
    await asyncio.sleep(0.01)  # let the task hit the sleep
    ok = await executor.cancel(job.job_id)
    assert ok
    # Wait for the task to actually finish processing CancelledError.
    for _ in range(50):
        await asyncio.sleep(0.01)
        if (await store.get_job(job.job_id)).status == JobStatus.CANCELLED:
            break
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.CANCELLED


# ---------------------------------------------------------------------------
# shutdown()
# ---------------------------------------------------------------------------

async def test_shutdown_drained_marks_clean(executor, store, reset_handlers):
    """Drain succeeds within grace → mark_clean_shutdown is called."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def fast(_job, _store):
        await asyncio.sleep(0.01)
    reset_handlers[JobType.GENERATE_WIKI] = fast

    fresh = await store.get_job(job.job_id)
    executor._spawn(fresh)
    drained = await executor.shutdown(grace_seconds=2)
    assert drained is True


async def test_shutdown_timeout_still_rescues_inflight(
    executor, store, reset_handlers,
):
    """Drain timeout → in-flight task gets cancelled → run-loop rescue
    routes to PENDING URGENT. shutdown_clean is now always marked clean
    because the rescue path makes resume safe regardless of drain timing.
    The drained boolean is informational, not a correctness gate."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def slow(_job, _store):
        await asyncio.sleep(60)  # too long; will be cancelled by shutdown
    reset_handlers[JobType.GENERATE_WIKI] = slow

    fresh = await store.get_job(job.job_id)
    executor._spawn(fresh)
    # Tiny grace so the test is fast.
    drained = await executor.shutdown(grace_seconds=0.05)
    assert drained is False  # informational

    # Wait briefly for the cancelled task to write its rescue transition.
    for _ in range(50):
        await asyncio.sleep(0.02)
        if (await store.get_job(job.job_id)).status == JobStatus.PENDING:
            break

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT


async def test_reconcile_rescues_running_after_unclean_shutdown(
    executor, store, reset_handlers, db_path,
):
    """If the previous server died WITHOUT calling shutdown() (kill -9,
    OOM, panic), shutdown_clean stays false but RUNNING jobs are STILL
    rescued by reconcile_on_startup — not marked FAILED. The handler's
    disk-authoritative resume covers the rest."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    # Don't call executor.shutdown() — simulate a hard crash.
    # shutdown_clean stays false in the DB.

    fresh_store = JobStore(db_path=str(db_path))
    await fresh_store.reconcile_on_startup()
    refreshed = await fresh_store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT
    assert refreshed.requeue_count == 1
    # No spurious crash_recovery error string.
    assert refreshed.error is None


async def test_reconcile_poison_pill_after_too_many_resumes(
    store, db_path, reset_handlers,
):
    """A job that crashes the backend on every dequeue is eventually
    transitioned to FAILED with reason=poison_pill, not rescued forever."""
    from api.job_store import POISON_PILL_CAP

    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    # Pre-load requeue_count to one below the cap so a single reconcile
    # pushes us over. We mutate the row directly since there's no
    # public setter.
    import sqlite3
    with sqlite3.connect(str(db_path)) as c:
        c.execute(
            "UPDATE jobs SET requeue_count=? WHERE job_id=?",
            (POISON_PILL_CAP, job.job_id),
        )
        c.commit()

    fresh_store = JobStore(db_path=str(db_path))
    await fresh_store.reconcile_on_startup()
    refreshed = await fresh_store.get_job(job.job_id)
    assert refreshed.status == JobStatus.FAILED
    assert refreshed.error == "poison_pill_after_resume"


async def test_shutdown_no_running_tasks_marks_clean(executor, store):
    drained = await executor.shutdown(grace_seconds=0.05)
    assert drained is True


# ---------------------------------------------------------------------------
# LIVE-FOUND ZOMBIE (2026-07-10): cancelling a job that is WAITING for the
# per-provider LLM lock must still write the CANCELLED transition. Before
# the fix, the CancelledError landed on the lock-acquisition await — outside
# _run()'s handler — so the task died with the job stuck in RUNNING forever
# (and later cancels 409'd because the task registry was already empty).
# ---------------------------------------------------------------------------

async def test_cancel_while_waiting_for_provider_lock(
        executor, store, reset_handlers):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(_job, _store):
        started.set()
        await release.wait()

    reset_handlers[JobType.STALE_UPDATE] = slow

    # Two LLM jobs, same provider: the second must queue on the lock.
    j1 = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS)
    j2 = await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key("local", "alice", "otherrepo", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS)
    for j in (j1, j2):
        await store.transition(j.job_id, JobStatus.RUNNING)

    executor._spawn(j1)
    await started.wait()                      # j1 holds the provider lock
    executor._spawn(j2)
    await asyncio.sleep(0.05)                 # j2 parks on the lock await

    # Cancel the LOCK-WAITER. Pre-fix: task died silently, status stayed
    # RUNNING, and the job was uncancellable forever after.
    assert await executor.cancel(j2.job_id) is True
    for _ in range(100):
        if (await store.get_job(j2.job_id)).status is JobStatus.CANCELLED:
            break
        await asyncio.sleep(0.02)
    assert (await store.get_job(j2.job_id)).status is JobStatus.CANCELLED

    # The runner is untouched by the waiter's cancellation and still
    # cancels cleanly through _run's own handler (both poles).
    assert (await store.get_job(j1.job_id)).status is JobStatus.RUNNING
    assert await executor.cancel(j1.job_id) is True
    for _ in range(100):
        if (await store.get_job(j1.job_id)).status is JobStatus.CANCELLED:
            break
        await asyncio.sleep(0.02)
    assert (await store.get_job(j1.job_id)).status is JobStatus.CANCELLED


async def test_shutdown_drain_of_lock_waiter_rescues_to_pending(
        executor, store, reset_handlers):
    """The OTHER cancel origin (shutdown drain, not user): a lock-waiting
    task must be rescued to PENDING/URGENT — not zombie, not CANCELLED."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(_job, _store):
        started.set()
        await release.wait()

    reset_handlers[JobType.STALE_UPDATE] = slow

    j1 = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS)
    j2 = await store.create_job(
        job_type=JobType.STALE_UPDATE,
        repo_key=make_repo_key("local", "alice", "otherrepo", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS)
    for j in (j1, j2):
        await store.transition(j.job_id, JobStatus.RUNNING)

    executor._spawn(j1)
    await started.wait()
    executor._spawn(j2)
    await asyncio.sleep(0.05)

    # Shutdown with a zero grace window cancels both in-flight tasks with
    # NO user_cancelled marks -> both route to the rescue path.
    await executor.shutdown(grace_seconds=0)
    s2 = (await store.get_job(j2.job_id)).status
    assert s2 is JobStatus.PENDING, f"lock-waiter should be rescued, got {s2}"

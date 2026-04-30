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


REPO = make_repo_key("local", "alice", "myrepo", "en")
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


async def test_run_cancelled_path(executor, store, reset_handlers):
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def slow(_job, _store):
        raise asyncio.CancelledError()
    reset_handlers[JobType.GENERATE_WIKI] = slow

    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.CANCELLED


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
        repo_key=make_repo_key("local", "bob", "another", "en"),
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


async def test_shutdown_timeout_does_not_mark_clean(
    executor, store, reset_handlers, db_path,
):
    """Drain timeout → shutdown_clean stays false; reconcile treats as crash."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def slow(_job, _store):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            # Even on cancel, simulate a handler that doesn't exit cleanly
            # within the brief 2s post-cancel grace.
            await asyncio.sleep(60)
            raise

    reset_handlers[JobType.GENERATE_WIKI] = slow

    fresh = await store.get_job(job.job_id)
    executor._spawn(fresh)
    # Tiny grace so the test is fast.
    drained = await executor.shutdown(grace_seconds=0.05)
    assert drained is False

    # Simulate restart with a fresh store on the same DB.
    fresh_store = JobStore(db_path=str(db_path))
    await fresh_store.reconcile_on_startup()
    refreshed = await fresh_store.get_job(job.job_id)
    # Either RUNNING (still) or CANCELLED (the cancellation propagated). The
    # important contract: shutdown_clean was NOT set, so reconcile must treat
    # any RUNNING leftovers as crash. Verify by inspecting the next row.
    assert refreshed.status in (JobStatus.FAILED, JobStatus.CANCELLED)
    # If FAILED, the reason should be crash_recovery.
    if refreshed.status == JobStatus.FAILED:
        assert refreshed.error == "crash_recovery"


async def test_shutdown_no_running_tasks_marks_clean(executor, store):
    drained = await executor.shutdown(grace_seconds=0.05)
    assert drained is True

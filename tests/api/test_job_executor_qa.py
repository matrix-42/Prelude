"""QA gap-fill tests for api.job_executor.

These are *boundary* tests authored by the QA agent to cover scenarios
not exercised by tests/api/test_job_executor.py. Each test names the
SCHEDULER.md contract it defends in its docstring.

Kept in a separate file so impl-agent edits to test_job_executor.py
don't conflict with QA-owned tests.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Optional

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    RateLimitError,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore
from api.job_executor import JobExecutor
from api import jobs as jobs_pkg


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
REPO_B = make_repo_key("local", "bob", "another", "en", "main")
PROVIDER = "claude-code-subscription"
PROVIDER_B = "fake-second-provider"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


@pytest.fixture
def executor(store):
    return JobExecutor(store, candidate_providers={PROVIDER, PROVIDER_B})


@pytest.fixture
def reset_handlers():
    snapshot = dict(jobs_pkg.JOB_HANDLERS)
    yield jobs_pkg.JOB_HANDLERS
    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


async def _new_pending(store, *, repo_key=REPO, provider=PROVIDER, owner="alice",
                       repo="myrepo"):
    return await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=repo_key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=provider,
        params={**PARAMS, "owner": owner, "repo": repo, "provider": provider},
    )


async def _wait_for(store, job_id, statuses, timeout=2.0):
    """Poll get_job until status is in `statuses` or timeout. Returns the job."""
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        j = await store.get_job(job_id)
        if j and j.status in statuses:
            return j
        await asyncio.sleep(0.01)
    return await store.get_job(job_id)


# ---------------------------------------------------------------------------
# Gap 1: run() loop end-to-end — proves dequeue → dispatch wiring works.
# ---------------------------------------------------------------------------

async def test_run_loop_dispatches_pending_job(executor, store, reset_handlers,
                                               monkeypatch):
    """A PENDING job created while run() is active should reach COMPLETED.

    SCHEDULER.md §"Component: JobExecutor" — the run() loop is the entry point.
    Without coverage here, a bug in the loop body would ship.
    """
    # Tighten the idle-sleep so the test is fast.
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.01)

    completed = asyncio.Event()

    async def ok(_job, _store):
        completed.set()
    reset_handlers[JobType.GENERATE_WIKI] = ok

    loop_task = asyncio.create_task(executor.run())
    try:
        await _new_pending(store)
        await asyncio.wait_for(completed.wait(), timeout=2.0)
        # Give the post-handler transition a tick to flush.
        await asyncio.sleep(0.05)
    finally:
        executor._draining.set()
        loop_task.cancel()
        try:
            await loop_task
        except (asyncio.CancelledError, BaseException):
            pass

    job = (await store.list_jobs(repo_key=REPO))[0]
    assert job.status == JobStatus.COMPLETED


# ---------------------------------------------------------------------------
# Gap 2: _draining stops new dispatch.
# ---------------------------------------------------------------------------

async def test_run_stops_dequeueing_when_draining(executor, store,
                                                  reset_handlers, monkeypatch):
    """A job created AFTER _draining is set must remain PENDING.

    SCHEDULER.md §"Boundary contracts" — two-phase shutdown: phase 1 stops
    dequeuing. Originally weakened to a liveness check because the impl had
    a race window (dequeue → _draining.set → spawn). Resolved in commit
    5ebff6b which added a post-dequeue draining check + JobStore.rollback_dequeue
    to revert RUNNING → PENDING outside the state machine. This test now
    exercises the strict contract.
    """
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.01)

    started = asyncio.Event()

    async def slow(_job, _store):
        started.set()
        await asyncio.sleep(0.02)
    reset_handlers[JobType.GENERATE_WIKI] = slow

    loop_task = asyncio.create_task(executor.run())

    # Job 1: picked up before draining.
    await _new_pending(store)
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Phase 1: stop dequeueing.
    executor._draining.set()

    # Job 2 created AFTER drain — must remain PENDING.
    await _new_pending(store, repo_key=REPO_B, owner="bob", repo="another")

    # Wait for the loop to exit so any in-flight dequeue is fully resolved.
    try:
        await asyncio.wait_for(loop_task, timeout=1.0)
    except asyncio.TimeoutError:
        loop_task.cancel()
        pytest.fail("run() did not exit within 1s after _draining was set")

    job_b = (await store.list_jobs(repo_key=REPO_B))[0]
    assert job_b.status == JobStatus.PENDING, (
        f"Executor dispatched a job after _draining was set "
        f"(status={job_b.status})"
    )


# ---------------------------------------------------------------------------
# Gap 3: Two providers run in parallel (per-provider lock isolation).
# ---------------------------------------------------------------------------

async def test_different_providers_run_in_parallel(executor, store,
                                                   reset_handlers):
    """Two LLM jobs on DIFFERENT providers must overlap in time.

    SCHEDULER.md §"Component: JobExecutor" — "Two jobs on different providers
    can run in parallel." A regression that promotes the per-provider lock to
    a global one would silently slow down a multi-provider deployment.
    """
    job_a = await _new_pending(store, provider=PROVIDER)
    job_b = await _new_pending(store, repo_key=REPO_B, provider=PROVIDER_B,
                               owner="bob", repo="another")
    await store.transition(job_a.job_id, JobStatus.RUNNING)
    await store.transition(job_b.job_id, JobStatus.RUNNING)

    in_flight = 0
    max_in_flight = 0
    lock = asyncio.Lock()

    async def slow(_job, _store):
        nonlocal in_flight, max_in_flight
        async with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        async with lock:
            in_flight -= 1
    reset_handlers[JobType.GENERATE_WIKI] = slow

    fa = await store.get_job(job_a.job_id)
    fb = await store.get_job(job_b.job_id)
    await asyncio.gather(
        executor._run_with_provider_lock(fa),
        executor._run_with_provider_lock(fb),
    )

    assert max_in_flight == 2, (
        "Different-provider jobs were serialized — per-provider lock leaked "
        "into a global one."
    )


# ---------------------------------------------------------------------------
# G4 — Cancel during RetryableError backoff.
# RetryableError sets the row to PENDING with future retry_at; the user can
# click Cancel before retry_at passes. Must transition to CANCELLED and
# never run the handler again.
# ---------------------------------------------------------------------------

async def test_cancel_pending_with_future_retry_at_transitions_to_cancelled(
    executor, store, reset_handlers,
):
    """A job in PENDING with retry_at in the future (RetryableError backoff)
    is dequeue-blocked until retry_at passes. Cancelling it before retry_at
    must move it directly to CANCELLED — and dequeue_next must never pick
    it up afterwards even after retry_at would have fired.
    """
    from api.job_model import RetryableError

    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    handler_calls = {"n": 0}

    async def transient(_job, _store):
        handler_calls["n"] += 1
        raise RetryableError("net glitch")
    reset_handlers[JobType.GENERATE_WIKI] = transient

    # First run sets the job to PENDING with future retry_at.
    await executor._run(job)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.retry_at is not None
    assert handler_calls["n"] == 1

    # Cancel before retry_at passes.
    ok = await executor.cancel(job.job_id)
    assert ok is True
    cancelled = await store.get_job(job.job_id)
    assert cancelled.status == JobStatus.CANCELLED

    # Dequeue must NOT pick it up even after retry_at would have passed.
    # (Cancelled jobs are terminal; quota-gate aside, dequeue_next must
    # filter on status=PENDING.)
    picked = await store.dequeue_next({PROVIDER})
    assert picked is None or picked.job_id != job.job_id
    assert handler_calls["n"] == 1, (
        "handler ran a second time despite the job being CANCELLED"
    )


# ---------------------------------------------------------------------------
# Resume_context preservation: handler writes survive the executor's
# RATE_LIMITED transition. Bug fixed in commit 393cdd9 — executor used to
# pass `resume_context=job.resume_dict()` (dequeue-time snapshot) which
# clobbered the freshly-written DB row with empty data.
# ---------------------------------------------------------------------------

async def test_handler_resume_context_survives_rate_limited_transition(
    executor, store, reset_handlers,
):
    """Handler calls store.update_resume_context() then raises RateLimitError.
    The transition to RATE_LIMITED must preserve the handler's checkpoint —
    not overwrite it with the dequeue-time snapshot.

    Pre-fix this test would have read back `{}` (the in-memory PreludeJob's
    stale snapshot, written through transition's resume_context kwarg).
    """
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    HANDLER_CHECKPOINT = {
        "current_module": "webservice",
        "pages_done": ["coordinator__page-1", "coordinator__page-2"],
        "pages_pending": ["webservice__page-1"],
    }

    async def rl(_job, s):
        await s.update_resume_context(_job.job_id, HANDLER_CHECKPOINT)
        raise RateLimitError(retry_at=None, scope="provider",
                             provider=PROVIDER, message="overloaded")
    reset_handlers[JobType.GENERATE_WIKI] = rl

    fresh = await store.get_job(job.job_id)
    await executor._run(fresh)

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.RATE_LIMITED
    persisted = refreshed.resume_dict()
    assert persisted == HANDLER_CHECKPOINT, (
        f"executor clobbered the handler's checkpoint; got {persisted}"
    )


# ---------------------------------------------------------------------------
# Gap 4: cancel() of a RATE_LIMITED job.
# ---------------------------------------------------------------------------

async def test_cancel_rate_limited_job(executor, store):
    """RATE_LIMITED → CANCELLED is in the state machine; cancel must work.

    SCHEDULER.md state machine table: RATE_LIMITED → CANCELLED via cancel
    endpoint. After cancellation, the scheduler must not later promote it.
    """
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={"current_module": "m"},
        retry_at=now_aware() + timedelta(hours=1),
        error="overloaded",
    )

    ok = await executor.cancel(job.job_id)
    assert ok is True
    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.CANCELLED


# ---------------------------------------------------------------------------
# Gap 5: cancel() of terminal job returns False.
# ---------------------------------------------------------------------------

async def test_cancel_completed_job_returns_false(executor, store,
                                                  reset_handlers):
    """COMPLETED jobs are not cancellable. HTTP layer maps False → 409.

    SCHEDULER.md API surface: COMPLETED → 409 on cancel.
    """
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def ok(_j, _s):
        return None
    reset_handlers[JobType.GENERATE_WIKI] = ok
    await executor._run(job)
    assert (await store.get_job(job.job_id)).status == JobStatus.COMPLETED

    assert await executor.cancel(job.job_id) is False


async def test_cancel_failed_job_returns_false(executor, store, reset_handlers):
    """FAILED jobs are not cancellable either."""
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def boom(_j, _s):
        raise RuntimeError("nope")
    reset_handlers[JobType.GENERATE_WIKI] = boom
    await executor._run(job)
    assert (await store.get_job(job.job_id)).status == JobStatus.FAILED

    assert await executor.cancel(job.job_id) is False


# ---------------------------------------------------------------------------
# Gap 6: RateLimitError scope="job" does NOT touch provider quota.
# ---------------------------------------------------------------------------

async def test_rate_limit_scope_job_does_not_block_provider(
    executor, store, reset_handlers,
):
    """A job-scoped rate limit must not poison the whole provider's quota.

    job_executor.py: `if e.scope in ("global", "provider"): set_unavailable(...)`
    The `scope="job"` branch is otherwise unreachable in tests.
    """
    job = await _new_pending(store)
    await store.transition(job.job_id, JobStatus.RUNNING)

    async def rl(_j, s):
        await s.update_resume_context(_j.job_id, {})
        raise RateLimitError(retry_at=None, scope="job", provider=PROVIDER,
                             message="this job hit a per-job cap")
    reset_handlers[JobType.GENERATE_WIKI] = rl

    fresh = await store.get_job(job.job_id)
    await executor._run(fresh)

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.RATE_LIMITED
    quota = await store.get_quota(PROVIDER)
    assert quota.available is True, (
        "scope='job' rate limit incorrectly marked the whole provider unavailable"
    )


# ---------------------------------------------------------------------------
# Gap 7: dequeue exception does not kill the loop.
# ---------------------------------------------------------------------------

async def test_run_survives_dequeue_exception(executor, store, reset_handlers,
                                              monkeypatch):
    """A transient store error must not crash the executor loop.

    job_executor.py: try/except around dequeue with an idle sleep.
    """
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.01)

    calls = {"n": 0}
    real_dequeue = store.dequeue_next

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient db blip")
        return await real_dequeue(*args, **kwargs)
    monkeypatch.setattr(store, "dequeue_next", flaky)

    completed = asyncio.Event()

    async def ok(_j, _s):
        completed.set()
    reset_handlers[JobType.GENERATE_WIKI] = ok

    loop_task = asyncio.create_task(executor.run())
    try:
        await _new_pending(store)
        await asyncio.wait_for(completed.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
    finally:
        executor._draining.set()
        loop_task.cancel()
        try:
            await loop_task
        except (asyncio.CancelledError, BaseException):
            pass

    job = (await store.list_jobs(repo_key=REPO))[0]
    assert job.status == JobStatus.COMPLETED
    assert calls["n"] >= 2, "loop did not retry after the dequeue exception"


# ---------------------------------------------------------------------------
# Gap 8: mixed-drain shutdown returns drained=False.
# ---------------------------------------------------------------------------

@pytest.mark.slow  # ~5.1s: executor partial-drain shutdown with a real drain-timeout wait
async def test_shutdown_partial_drain_returns_false(executor, store,
                                                    reset_handlers):
    """One fast + one slow handler ⇒ drained=False (all-or-nothing).

    SCHEDULER.md §"Boundary contracts" — shutdown_clean=true ONLY when every
    in-flight task drained inside the grace window.
    """
    job_fast = await _new_pending(store, repo_key=REPO, provider=PROVIDER)
    job_slow = await _new_pending(store, repo_key=REPO_B, provider=PROVIDER_B,
                                  owner="bob", repo="another")
    await store.transition(job_fast.job_id, JobStatus.RUNNING)
    await store.transition(job_slow.job_id, JobStatus.RUNNING)

    async def handler(job, _store):
        if job.job_id == job_fast.job_id:
            await asyncio.sleep(0.01)
        else:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                # Refuse to exit cleanly inside the post-cancel grace.
                await asyncio.sleep(60)
                raise
    reset_handlers[JobType.GENERATE_WIKI] = handler

    fa = await store.get_job(job_fast.job_id)
    fb = await store.get_job(job_slow.job_id)
    executor._spawn(fa)
    executor._spawn(fb)

    drained = await executor.shutdown(grace_seconds=0.1)
    assert drained is False, (
        "shutdown reported clean drain even though one handler was still running"
    )

"""Restart-survival tests — TEST_COVERAGE.md §5.1.

SCHEDULER.md §"Boundary contracts":
  > Crash vs graceful — A `shutdown_clean` flag distinguishes them. Graceful
  > shutdown requeues `RUNNING → PENDING (URGENT)`. Crash (or grace-window
  > timeout) transitions `RUNNING → FAILED`.

These tests exercise `JobStore.reconcile_on_startup()` directly across two
sequential JobStore instances on the same SQLite file. Faster + more
deterministic than driving the FastAPI lifespan; the contract under test
is the store transition logic, not the wiring.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


async def _new_running(store: JobStore) -> str:
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING,
                           started_at=now_aware())
    return job.job_id


# ---------------------------------------------------------------------------
# Crash recovery: shutdown_clean=false → RUNNING jobs are RESCUED to
# PENDING URGENT (per user requirement: rescue should handle all unexpected
# cancel/kill/api fault). Failure is reserved for the poison-pill cap.
# ---------------------------------------------------------------------------

async def test_crash_recovery_rescues_running_jobs_to_pending_urgent(db_path):
    """Process A leaves the DB without `mark_clean_shutdown` (kill -9, OOM,
    panic). Process B's `reconcile_on_startup` must rescue RUNNING jobs to
    PENDING with priority=URGENT — not fail them. Disk-authoritative
    resume in the handler skips already-completed work."""
    store_a = JobStore(db_path=str(db_path))
    job_id = await _new_running(store_a)
    # Process A "crashes" — never calls mark_clean_shutdown.
    del store_a

    # Process B starts.
    store_b = JobStore(db_path=str(db_path))
    await store_b.reconcile_on_startup()

    refreshed = await store_b.get_job(job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT
    assert refreshed.requeue_count == 1
    # Rescued, not failed — error must be cleared.
    assert refreshed.error is None
    assert refreshed.completed_at is None


# ---------------------------------------------------------------------------
# Graceful recovery: shutdown_clean=true → RUNNING jobs → PENDING(URGENT, RETRY).
# ---------------------------------------------------------------------------

async def test_graceful_resume_running_jobs_to_pending_urgent_retry(db_path):
    """Process A drains cleanly (`mark_clean_shutdown`). Process B's
    `reconcile_on_startup` must move RUNNING jobs back to PENDING with
    priority=URGENT and trigger=RETRY (so they are picked first on resume).
    `retry_at` must be cleared so dequeue_next will pick them immediately.
    """
    store_a = JobStore(db_path=str(db_path))
    job_id = await _new_running(store_a)
    await store_a.mark_clean_shutdown()
    del store_a

    store_b = JobStore(db_path=str(db_path))
    await store_b.reconcile_on_startup()

    refreshed = await store_b.get_job(job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT
    assert refreshed.trigger == TriggerType.RETRY
    assert refreshed.retry_at is None


# ---------------------------------------------------------------------------
# Reconcile writes a transition event for audit.
# ---------------------------------------------------------------------------

async def test_reconcile_writes_transition_event_for_each_recovered_job(db_path):
    store_a = JobStore(db_path=str(db_path))
    job_id_1 = await _new_running(store_a)
    # Second running job to ensure all are walked.
    job_id_2 = await store_a.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("local", "bob", "another", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params={**PARAMS, "owner": "bob", "repo": "another"},
    )
    await store_a.transition(job_id_2.job_id, JobStatus.RUNNING)
    del store_a

    store_b = JobStore(db_path=str(db_path))
    await store_b.reconcile_on_startup()

    events_1 = await store_b.list_events(job_id_1)
    events_2 = await store_b.list_events(job_id_2.job_id)
    # Each should have at least one transition event from reconcile.
    crash_marker_1 = [e for e in events_1
                      if e.kind == "transition"
                      and "crash_recovery" in (e.payload or "")]
    crash_marker_2 = [e for e in events_2
                      if e.kind == "transition"
                      and "crash_recovery" in (e.payload or "")]
    assert crash_marker_1, "no crash_recovery transition event for job 1"
    assert crash_marker_2, "no crash_recovery transition event for job 2"


# ---------------------------------------------------------------------------
# Reconcile resets shutdown_clean=0 for the now-running session.
# ---------------------------------------------------------------------------

async def test_reconcile_resets_shutdown_clean_for_new_session(db_path):
    """After reconcile, the second restart (no mark_clean_shutdown in
    between) must still rescue RUNNING jobs — shutdown_clean is reset by
    every reconcile, but the contract is "always rescue". The flag is
    informational (recorded in the transition event's reason), not a
    correctness gate.
    """
    store_a = JobStore(db_path=str(db_path))
    job_id_1 = await _new_running(store_a)
    await store_a.mark_clean_shutdown()
    del store_a

    # Restart 1 — graceful path.
    store_b = JobStore(db_path=str(db_path))
    await store_b.reconcile_on_startup()
    refreshed_1 = await store_b.get_job(job_id_1)
    assert refreshed_1.status == JobStatus.PENDING

    # Now in store_b, start a new job and let it crash (no mark_clean_shutdown).
    job_id_2 = await _new_running(store_b)
    del store_b

    # Restart 2 — shutdown_clean was reset to 0 by reconcile in store_b,
    # so this is the unclean path. Per the new rule, still rescue.
    store_c = JobStore(db_path=str(db_path))
    await store_c.reconcile_on_startup()
    refreshed_2 = await store_c.get_job(job_id_2)
    assert refreshed_2.status == JobStatus.PENDING
    assert refreshed_2.priority == Priority.URGENT


# ---------------------------------------------------------------------------
# Reconcile is a no-op when there are no RUNNING jobs.
# ---------------------------------------------------------------------------

async def test_reconcile_with_no_running_jobs_is_noop(db_path):
    store = JobStore(db_path=str(db_path))
    # Create a non-running job (PENDING).
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    # No mark_clean_shutdown — would normally be a "crash".
    await store.reconcile_on_startup()

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING, (
        "reconcile mutated a non-RUNNING job"
    )


# ---------------------------------------------------------------------------
# Reconcile leaves COMPLETED / FAILED / CANCELLED jobs alone.
# ---------------------------------------------------------------------------

async def test_reconcile_does_not_touch_terminal_jobs(db_path):
    """A job that finished before the crash must keep its terminal state."""
    store_a = JobStore(db_path=str(db_path))
    j_done = await store_a.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("local", "a", "done", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params={**PARAMS, "owner": "a", "repo": "done"},
    )
    await store_a.transition(j_done.job_id, JobStatus.RUNNING)
    await store_a.transition(j_done.job_id, JobStatus.COMPLETED,
                             completed_at=now_aware())

    j_fail = await store_a.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("local", "a", "fail", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params={**PARAMS, "owner": "a", "repo": "fail"},
    )
    await store_a.transition(j_fail.job_id, JobStatus.RUNNING)
    await store_a.transition(j_fail.job_id, JobStatus.FAILED,
                             completed_at=now_aware(), error="boom")
    del store_a

    store_b = JobStore(db_path=str(db_path))
    await store_b.reconcile_on_startup()

    assert (await store_b.get_job(j_done.job_id)).status == JobStatus.COMPLETED
    fail = await store_b.get_job(j_fail.job_id)
    assert fail.status == JobStatus.FAILED
    assert fail.error == "boom"  # not overwritten with 'crash_recovery'


# ---------------------------------------------------------------------------
# After crash recovery, the SAME params can start a fresh job (idempotency
# index does not block).
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# G7 — Drain + scheduler interaction.
# A scheduler tick that fires while the executor is in shutdown drain must
# not create dispatchable work the executor can never pick up.
# ---------------------------------------------------------------------------

async def test_scheduler_does_not_promote_during_executor_drain(db_path):
    """Scheduler `_promote_rate_limited` runs on its own loop, independent of
    the executor's drain. During shutdown, promoting RATE_LIMITED → PENDING
    is OK at the data layer (the row simply waits for the next executor),
    but ANY new PENDING work created during drain must NOT be picked up
    by the *current* executor. Verify by:
      1. Set up a RATE_LIMITED job whose retry_at has passed.
      2. Start the executor + scheduler.
      3. Drain the executor.
      4. While draining, fire the scheduler's promote pass.
      5. Confirm the job was promoted to PENDING (data plane works) but
         executor.run() did NOT pick it up (drain holds).
    """
    import asyncio
    from api.job_executor import JobExecutor
    from api.job_scheduler import JobScheduler
    from zoneinfo import ZoneInfo

    store = JobStore(db_path=str(db_path))

    # Seed a RATE_LIMITED job whose retry_at is already past.
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    from datetime import timedelta
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={"current_module": "m"},
        retry_at=now_aware() - timedelta(seconds=1),
    )

    executor = JobExecutor(store, candidate_providers={PROVIDER})
    scheduler = JobScheduler(store, tz=ZoneInfo("UTC"), tick_seconds=0.05)

    # Set draining BEFORE running anything so the executor never dispatches.
    executor._draining.set()

    # Manually run the scheduler's promote pass — promotion is a data
    # operation independent of the executor's drain state.
    await scheduler._promote_rate_limited()

    # Job should now be PENDING(URGENT, retry_at cleared).
    promoted = await store.get_job(job.job_id)
    assert promoted.status == JobStatus.PENDING
    assert promoted.priority == Priority.URGENT

    # Now the executor's run() loop, with _draining set, must NOT dispatch
    # the freshly-promoted job. Spin run() briefly and confirm.
    loop_task = asyncio.create_task(executor.run())
    try:
        await asyncio.wait_for(loop_task, timeout=0.5)
    except asyncio.TimeoutError:
        loop_task.cancel()
        pytest.fail("executor.run() did not exit despite _draining=True")

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING, (
        f"executor dispatched a job during drain (status={refreshed.status})"
    )


async def test_after_rescue_same_params_idempotent_returns_rescued(db_path):
    """The rescued job is now PENDING (active), so a new POST with the same
    params must be IDEMPOTENT and return the rescued job — not create a
    duplicate. This is the right outcome: the user just gets the existing
    in-flight work re-attached, no rework, no 409.
    """
    store_a = JobStore(db_path=str(db_path))
    crashed_id = await _new_running(store_a)
    del store_a

    store_b = JobStore(db_path=str(db_path))
    await store_b.reconcile_on_startup()
    rescued = await store_b.get_job(crashed_id)
    assert rescued.status == JobStatus.PENDING
    assert rescued.priority == Priority.URGENT

    # Same params → must return the rescued job (idempotent), not a new id.
    same = await store_b.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    assert same.job_id == crashed_id

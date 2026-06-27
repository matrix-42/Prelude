"""QA gap-fill tests for api.job_scheduler.

Each test names the SCHEDULER.md contract it defends. Kept in a separate
file so impl-agent edits to test_job_scheduler.py don't conflict with
QA-owned tests.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from zoneinfo import ZoneInfo

from api.job_model import (
    JobStatus,
    JobType,
    PoisonPillError,
    Priority,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore
from api.job_scheduler import JobScheduler


pytestmark = pytest.mark.api


REPO_A = make_repo_key("local", "alice", "repo_a", "en", "main")
REPO_B = make_repo_key("local", "bob", "repo_b", "en", "main")
REPO_C = make_repo_key("local", "carol", "repo_c", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "repo_a", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


@pytest.fixture
def scheduler(store):
    # Tight tick so test loops complete fast.
    return JobScheduler(store, tz=ZoneInfo("UTC"), tick_seconds=0.05)


# ---------------------------------------------------------------------------
# Gap 1: run() loop end-to-end — proves the tick wiring works.
# ---------------------------------------------------------------------------

async def test_run_loop_promotes_due_rate_limited_job(scheduler, store):
    """A RATE_LIMITED job whose retry_at has passed must be promoted by run().

    SCHEDULER.md §"Component: JobScheduler" — the run() loop is the entry
    point. Without coverage, a bug in the loop body would ship.
    """
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() - timedelta(seconds=1),
    )

    loop_task = asyncio.create_task(scheduler.run())
    try:
        # Wait for the next tick to fire.
        for _ in range(40):
            await asyncio.sleep(0.05)
            j = await store.get_job(job.job_id)
            if j.status == JobStatus.PENDING:
                break
    finally:
        scheduler.stop()
        try:
            await asyncio.wait_for(loop_task, timeout=1.0)
        except asyncio.TimeoutError:
            loop_task.cancel()
            pytest.fail("scheduler.run() did not exit within 1s of stop()")

    refreshed = await store.get_job(job.job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT


# ---------------------------------------------------------------------------
# Gap 2: stop() causes run() to exit.
# ---------------------------------------------------------------------------

async def test_stop_terminates_run_loop_promptly(scheduler):
    """Liveness: stop() must cause run() to return within bounded time.

    Important for graceful shutdown in lifespan handlers.
    """
    loop_task = asyncio.create_task(scheduler.run())
    await asyncio.sleep(0.1)  # let loop spin
    scheduler.stop()
    try:
        await asyncio.wait_for(loop_task, timeout=1.0)
    except asyncio.TimeoutError:
        loop_task.cancel()
        pytest.fail("scheduler.run() did not exit within 1s of stop()")


# ---------------------------------------------------------------------------
# Gap 3: PoisonPillError handling does not break the loop.
# ---------------------------------------------------------------------------

async def test_promote_continues_after_poison_pill(scheduler, store, monkeypatch):
    """A PoisonPillError in transition() must be logged and skipped, not crash.

    The handler's `except PoisonPillError: continue` is a load-bearing branch
    — without coverage, removing it would let one bad job freeze the scheduler.
    """
    job_a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    job_b = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_B,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER,
        params={**PARAMS, "owner": "bob", "repo": "repo_b"},
    )
    for j in (job_a, job_b):
        await store.transition(j.job_id, JobStatus.RUNNING)
        await store.transition(
            j.job_id, JobStatus.RATE_LIMITED,
            resume_context={}, retry_at=now_aware() - timedelta(seconds=1),
        )

    real_transition = store.transition
    poison_seen = {"n": 0}

    async def transition_first_poisons(job_id, new_status, **kwargs):
        if (job_id == job_a.job_id and new_status == JobStatus.PENDING
                and poison_seen["n"] == 0):
            poison_seen["n"] += 1
            raise PoisonPillError("simulated cap")
        return await real_transition(job_id, new_status, **kwargs)

    monkeypatch.setattr(store, "transition", transition_first_poisons)

    # Both A and B are due. A's promotion will raise PoisonPillError; B
    # must still get promoted in the same call.
    await scheduler._promote_rate_limited()

    refreshed_b = await store.get_job(job_b.job_id)
    assert refreshed_b.status == JobStatus.PENDING, (
        "PoisonPillError on job A blocked job B's promotion"
    )


# ---------------------------------------------------------------------------
# Gap 4: mark_schedule_fired is called after a successful fire.
# ---------------------------------------------------------------------------

async def test_fire_advances_last_fired_so_schedule_does_not_re_fire(
    scheduler, store,
):
    """If create_job succeeds but mark_schedule_fired is skipped, the same
    schedule will fire on EVERY tick — a real production hazard.

    Verify last_fired moves forward AND a second tick produces no new job.
    """
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="* * * * *", params={**PARAMS}, enabled=True,
    )
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2)
    )

    await scheduler._fire_cron_schedules()
    jobs_first = await store.list_jobs(repo_key=REPO_A)
    assert len(jobs_first) == 1

    # Second tick: no new job should be created (active job exists, last_fired moved).
    await scheduler._fire_cron_schedules()
    jobs_second = await store.list_jobs(repo_key=REPO_A)
    assert len(jobs_second) == 1, (
        "Schedule fired again — last_fired was not advanced after the first fire"
    )

    schedules = await store.list_schedules()
    last_fired_iso = schedules[0].last_fired
    assert last_fired_iso is not None
    last_fired = datetime.fromisoformat(last_fired_iso)
    assert last_fired > now_aware() - timedelta(minutes=1), (
        "last_fired was not advanced past the previous slot"
    )


# ---------------------------------------------------------------------------
# Gap 5: schedule.params flow into the created job.
# ---------------------------------------------------------------------------

async def test_fire_carries_schedule_params_into_job(scheduler, store):
    """The schedule's params must reach the created job — otherwise the
    handler can't run with the configured `excluded_dirs`/`custom_guidance`/etc.

    The impl reads `params = json.loads(sched.params or "{}")` and passes them
    into `create_job`. A regression that drops params silently would let
    scheduled runs use defaults instead of the configured behaviour.
    """
    custom = {**PARAMS, "custom_guidance": "focus on auth flows",
              "excluded_dirs": ["vendor", "node_modules"]}
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="* * * * *", params=custom, enabled=True,
    )
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2)
    )

    await scheduler._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO_A)
    assert len(jobs) == 1
    job_params = json.loads(jobs[0].params)
    assert job_params.get("custom_guidance") == "focus on auth flows"
    assert job_params.get("excluded_dirs") == ["vendor", "node_modules"]


# ---------------------------------------------------------------------------
# Gap 6: Multiple due schedules in one tick — all fire, isolated.
# ---------------------------------------------------------------------------

async def test_multiple_due_schedules_all_fire_in_single_tick(scheduler, store):
    """Three schedules due simultaneously must all fire. Failure of one must
    not block the others (impl wraps create_job in try/except)."""
    for repo, params in (
        (REPO_A, PARAMS),
        (REPO_B, {**PARAMS, "owner": "bob", "repo": "repo_b"}),
        (REPO_C, {**PARAMS, "owner": "carol", "repo": "repo_c"}),
    ):
        sched = await store.upsert_schedule(
            job_type=JobType.GENERATE_WIKI, repo_key=repo,
            cron="* * * * *", params=params, enabled=True,
        )
        await store.mark_schedule_fired(
            sched.id, fired_at=now_aware() - timedelta(minutes=2)
        )

    await scheduler._fire_cron_schedules()

    for repo in (REPO_A, REPO_B, REPO_C):
        jobs = await store.list_jobs(repo_key=repo)
        assert len(jobs) == 1, f"schedule for {repo} did not fire"
        assert jobs[0].trigger == TriggerType.SCHEDULED


# ---------------------------------------------------------------------------
# Gap 7: A failing schedule does not block sibling schedules.
# ---------------------------------------------------------------------------

async def test_failing_schedule_does_not_block_others(scheduler, store, monkeypatch):
    """If create_job for schedule A raises, schedule B must still fire.

    The impl logs and continues. A regression removing the try/except
    would freeze every schedule when one is misconfigured.
    """
    sched_a = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="* * * * *", params={**PARAMS}, enabled=True,
    )
    sched_b = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_B,
        cron="* * * * *",
        params={**PARAMS, "owner": "bob", "repo": "repo_b"}, enabled=True,
    )
    for s in (sched_a, sched_b):
        await store.mark_schedule_fired(
            s.id, fired_at=now_aware() - timedelta(minutes=2)
        )

    real_create = store.create_job
    fail_count = {"n": 0}

    async def boom_first_then_pass(*args, **kwargs):
        if kwargs.get("repo_key") == REPO_A and fail_count["n"] == 0:
            fail_count["n"] += 1
            raise RuntimeError("simulated DB blip")
        return await real_create(*args, **kwargs)
    monkeypatch.setattr(store, "create_job", boom_first_then_pass)

    await scheduler._fire_cron_schedules()

    jobs_b = await store.list_jobs(repo_key=REPO_B)
    assert len(jobs_b) == 1, (
        "Schedule B was blocked by an error in schedule A"
    )


# ---------------------------------------------------------------------------
# Gap 8: PoisonPillError on a promotion still allows the cron-fire pass.
# Contract question raised in docs/QA_HANDOFF.md — test stays skipped until
# IMPL decides whether promote and cron should share or split try/except.
# ---------------------------------------------------------------------------

async def test_run_tick_isolates_promote_and_cron_passes(
    scheduler, store, monkeypatch,
):
    """If _promote_rate_limited raises, _fire_cron_schedules must still
    run within the same tick.

    Resolved in QA_HANDOFF.md (commit ec1b5d2): JobScheduler.run() now wraps
    each pass in its own try/except, so a transient failure in promote does
    NOT block cron firing on the same tick.
    """
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="* * * * *", params={**PARAMS}, enabled=True,
    )
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2)
    )

    async def boom():
        raise RuntimeError("simulated promote failure")
    monkeypatch.setattr(scheduler, "_promote_rate_limited", boom)

    loop_task = asyncio.create_task(scheduler.run())
    try:
        for _ in range(40):
            await asyncio.sleep(0.05)
            jobs = await store.list_jobs(repo_key=REPO_A)
            if jobs:
                break
    finally:
        scheduler.stop()
        try:
            await asyncio.wait_for(loop_task, timeout=1.0)
        except asyncio.TimeoutError:
            loop_task.cancel()

    jobs = await store.list_jobs(repo_key=REPO_A)
    assert len(jobs) == 1, (
        "promote error blocked cron from firing in the same tick"
    )

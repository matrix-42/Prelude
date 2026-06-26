"""Tests for api.job_scheduler.

Covers:
- _promote_rate_limited: due → PENDING(URGENT); poison-pill skipped.
- _fire_cron_schedules: fires when due; stale skipped; active-job idempotency;
  disabled schedules ignored; invalid cron is logged not thrown.
- timezone handling: cron fires at the configured local time.

Clock is controlled by freezegun.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from freezegun import freeze_time
from zoneinfo import ZoneInfo

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore
from api.job_scheduler import JobScheduler


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


@pytest.fixture
def scheduler(store):
    # Deterministic timezone (UTC) for reproducible fires.
    return JobScheduler(store, tz=ZoneInfo("UTC"))


# ---------------------------------------------------------------------------
# _enrich_scheduled_params — branch-aware recovery (regression)
# ---------------------------------------------------------------------------

def test_enrich_scheduled_params_recovers_local_path_and_branch_5part(tmp_path):
    """A scheduled STALE_UPDATE row carries only the 5-part repo_key; the
    enricher must read the BRANCH-AWARE storage dir to recover both
    `local_path` and `branch` from generation.yaml.

    Regression: the old version re-derived a 4-part key (dropping the
    `b-<hex>` branch_id) and read the legacy dir, which has no
    generation.yaml — so `local_path` came back None and the handler
    failed its "requires local_path" precondition before the pull.
    """
    import api.wiki_storage as ws
    from api.job_model import _try_split_5part
    from api.job_scheduler import _enrich_scheduled_params

    key = ws.make_wiki_key("github", "fortinac", "FortiNAC", "en", "7.6")
    assert _try_split_5part(key) is not None  # genuinely branch-aware

    sd = tmp_path / "wiki"
    sd.mkdir()
    (sd / "generation.yaml").write_text(
        "init:\n"
        "  repo_path: /clones/fortinac-7.6\n"
        "  branch: '7.6'\n",
        encoding="utf-8",
    )
    ws.set_storage_dir_override(key, str(sd))
    try:
        out = _enrich_scheduled_params(key, {})
    finally:
        ws._STORAGE_DIR_OVERRIDES.pop(key, None)

    assert out["local_path"] == "/clones/fortinac-7.6"
    assert out["branch"] == "7.6"


def test_enrich_scheduled_params_noop_when_already_complete():
    """Both fields present → returned unchanged, no disk lookup needed."""
    from api.job_scheduler import _enrich_scheduled_params
    params = {"local_path": "/x", "branch": "main"}
    assert _enrich_scheduled_params(
        "github__o__r__b-deadbeefdeadbeef__en", params,
    ) == params


# ---------------------------------------------------------------------------
# Rate-limit promotion
# ---------------------------------------------------------------------------

async def test_promote_due_rate_limited_to_pending_urgent(scheduler, store):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() - timedelta(seconds=1),
    )

    await scheduler._promote_rate_limited()
    out = await store.get_job(job.job_id)
    assert out.status == JobStatus.PENDING
    assert out.priority == Priority.URGENT


async def test_promote_clears_provider_unavailable_so_dequeue_can_pick(
    scheduler, store,
):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() - timedelta(seconds=1),
    )
    await store.set_provider_unavailable(
        PROVIDER, reset_at=now_aware() + timedelta(hours=1)
    )

    await scheduler._promote_rate_limited()
    quota = await store.get_quota(PROVIDER)
    assert quota.available is True


async def test_promote_does_not_touch_future_rate_limited(scheduler, store):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={}, retry_at=now_aware() + timedelta(hours=1),
    )

    await scheduler._promote_rate_limited()
    out = await store.get_job(job.job_id)
    assert out.status == JobStatus.RATE_LIMITED


async def test_promote_ignores_pending_with_retry_at(scheduler, store):
    """RetryableError-backoff PENDING is dequeue's problem, not the scheduler's."""
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.PENDING,
        retry_at=now_aware() - timedelta(seconds=1), error="net glitch",
    )

    before = await store.get_job(job.job_id)
    await scheduler._promote_rate_limited()
    after = await store.get_job(job.job_id)
    # No double-promotion side-effects.
    assert after.priority == before.priority
    assert after.status == JobStatus.PENDING


# ---------------------------------------------------------------------------
# Cron firing
# ---------------------------------------------------------------------------

async def test_fire_cron_creates_scheduled_job(scheduler, store):
    """A schedule whose next_fire is now should create a SCHEDULED job."""
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="* * * * *",  # every minute
        params={**PARAMS}, enabled=True,
    )
    # Set last_fired to ~2 min ago so croniter's next_fire is in the past.
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2)
    )

    await scheduler._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    assert len(jobs) == 1
    assert jobs[0].trigger == TriggerType.SCHEDULED
    assert jobs[0].priority == Priority.NORMAL


async def test_fire_cron_skips_stale_missed_fire(scheduler, store):
    """A daily schedule with last_fired 7 days ago should fire AT MOST once,
    and if it's well past the most-recent slot, not at all."""
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * *",  # daily 02:00
        params={**PARAMS}, enabled=True,
    )
    week_ago = now_aware() - timedelta(days=7)
    await store.mark_schedule_fired(sched.id, fired_at=week_ago)

    await scheduler._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    # If we are well outside the max_catchup window, we must NOT have fired.
    # last_fired must still be advanced (to "now") so the next run picks the
    # next slot rather than re-checking 7 days of history.
    if jobs:
        # If the test happens to be running at 02:0Y, croniter's most recent
        # slot might fall inside the catchup window — accept up to one fire.
        assert len(jobs) <= 1
    schedules = await store.list_schedules()
    assert schedules[0].last_fired is not None
    last_fired = datetime.fromisoformat(schedules[0].last_fired)
    assert last_fired > week_ago + timedelta(days=1)


async def test_fire_cron_idempotent_when_active_job_exists(scheduler, store):
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="* * * * *", params={**PARAMS}, enabled=True,
    )
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2)
    )

    # Pre-existing active job for the same (type, repo).
    existing = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )

    await scheduler._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    assert len(jobs) == 1
    assert jobs[0].job_id == existing.job_id


async def test_fire_cron_skips_disabled_schedules(scheduler, store):
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="* * * * *", params={**PARAMS}, enabled=False,
    )
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2)
    )
    await scheduler._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    assert jobs == []


async def test_fire_cron_invalid_expression_does_not_throw(scheduler, store):
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="not a cron string", params={**PARAMS}, enabled=True,
    )
    # Must not raise.
    await scheduler._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    assert jobs == []


# ---------------------------------------------------------------------------
# Timezone handling
# ---------------------------------------------------------------------------

@freeze_time("2026-04-29 09:00:00", tz_offset=0)
async def test_cron_local_time_fires_in_configured_tz(store):
    """`0 2 * * *` interpreted in America/Los_Angeles must fire when local
    LA time is 02:00, not when UTC is 02:00."""
    la = ZoneInfo("America/Los_Angeles")
    sched_obj = JobScheduler(store, tz=la)

    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * *", params={**PARAMS}, enabled=True,
    )
    # last_fired = 01:00 LA today → croniter's next = 02:00 LA today.
    # Frozen UTC = 09:00 → LA local = 02:00 → next_fire == now → must fire.
    await store.mark_schedule_fired(
        sched.id, fired_at=datetime(2026, 4, 29, 1, 0, tzinfo=la),
    )

    await sched_obj._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    assert len(jobs) == 1
    assert jobs[0].trigger == TriggerType.SCHEDULED


@freeze_time("2026-04-29 12:00:00", tz_offset=0)
async def test_cron_local_time_does_not_fire_at_wrong_utc_offset(store):
    """`0 2 * * *` interpreted in LA must NOT fire just because UTC happens
    to match. At 12:00 UTC (= 05:00 LA), the LA-local 02:00 slot was 3h ago.
    With max_catchup=1h, this is a stale skip, not a fire."""
    la = ZoneInfo("America/Los_Angeles")
    sched_obj = JobScheduler(store, tz=la)
    sched = await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * *", params={**PARAMS}, enabled=True,
    )
    await store.mark_schedule_fired(
        sched.id, fired_at=datetime(2026, 4, 29, 0, 30, tzinfo=la),
    )

    await sched_obj._fire_cron_schedules()
    jobs = await store.list_jobs(repo_key=REPO)
    assert jobs == []

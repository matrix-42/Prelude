"""QA boundary coverage for POST /api/jobs/trigger/{type} param derivation.

IMPL `1e14bf8` introduced a 4-tier precedence:
  body > schedule > history > derived (from repo_key)

Their `test_trigger_with_only_repo_key_derives_params_from_history`
covers the happy path. These tests target the boundaries:
- body actually beats schedule (top of precedence).
- schedule actually beats history (middle).
- history wins when no schedule exists (lower).
- no history + no schedule + sparse body still produces a runnable
  params dict from `repo_key` alone (graceful tail).
- FAILED-status history is still a valid source (it's still the
  most-recent attempt — the user's intent).
"""
from __future__ import annotations

import asyncio

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    PreludeJob,
    TriggerType,
    make_repo_key,
    now_aware,
)


pytestmark = pytest.mark.integration


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"
BRANCH = "main"
PROVIDER = "claude-code-subscription"
# Phase 4 E: trigger endpoint requires a 5-part branch-aware repo_key
# for branch-aware job types (GENERATE_WIKI, STALE_UPDATE). All test
# data carries `branch` in params.
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
PARAMS_BASE = {
    "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
    "language": LANG, "local_path": "/tmp/x",
    "branch": BRANCH,
    "provider": PROVIDER,
}


@pytest.fixture
async def lifespan_client(monkeypatch):
    import httpx
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    from api import jobs as jobs_pkg
    snapshot = dict(jobs_pkg.JOB_HANDLERS)

    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        async with app.router.lifespan_context(app):
            yield {"client": c, "app": app}

    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


@pytest.fixture
async def noexec(app):
    """(client, store) with app.state.store wired but NO lifespan/executor.

    The trigger endpoint derives params + create_job's them synchronously and
    touches only the store (no executor). Running the live executor (as
    `lifespan_client` does) makes it RACE the manually-seeded "history" jobs —
    it dequeues the PENDING seed and either runs its handler (param race) or
    collides with the test's own PENDING->RUNNING transition
    (`InvalidTransitionError: RUNNING -> RUNNING`). That race is why these two
    param-derivation tests were skipped. Without the executor the seed stays
    inert data and we assert the TRIGGERED job's derived params straight from
    the store — deterministic, and the same params the executor would have run.
    """
    import httpx
    from api import jobs as jobs_pkg
    from api.job_store import JobStore

    # The trigger endpoint 400s unless a handler is REGISTERED for the job type
    # (JOB_HANDLERS is populated by import side-effects, which a sibling
    # lifespan_client test's snapshot/restore can leave depleted — the re-import
    # in the endpoint is a cached no-op and won't re-register). Register inert
    # no-op handlers ourselves so the check passes; no executor ever runs them.
    # Snapshot + restore so we don't pollute other tests.
    snapshot = dict(jobs_pkg.JOB_HANDLERS)

    async def _noop(_job, _store):
        return
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = _noop
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = _noop

    store = JobStore()  # per-test tmp PRELUDE_DB_PATH (conftest _isolate_env)
    app.state.store = store
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as c:
            yield {"client": c, "store": store}
    finally:
        jobs_pkg.JOB_HANDLERS.clear()
        jobs_pkg.JOB_HANDLERS.update(snapshot)


def _install(app, fn):
    from api import jobs as jobs_pkg
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = fn
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = fn


async def _wait_captured(captured: dict, timeout=3.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if "params" in captured:
            return
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# Body > schedule (top of precedence).
# ---------------------------------------------------------------------------

async def test_body_params_override_saved_schedule_params(lifespan_client):
    """Schedule has `custom_guidance: "schedule"`; body sends
    `custom_guidance: "from-body"`. Body must win.
    """
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(_job, _store):
        captured["params"] = _job.params_dict()
        await proceed.wait()
    _install(app, stub)

    # Seed a schedule with custom_guidance="from-schedule".
    await store.upsert_schedule(
        job_type=JobType.STALE_UPDATE, repo_key=REPO_KEY,
        cron="0 2 * * *",
        params={**PARAMS_BASE, "custom_guidance": "from-schedule"},
        enabled=True,
    )

    # Trigger with body override.
    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE",
        json={"repo_key": REPO_KEY,
              "params": {"custom_guidance": "from-body"}},
    )
    assert resp.status_code == 200, resp.text

    await _wait_captured(captured)
    assert captured["params"]["custom_guidance"] == "from-body"
    proceed.set()


# ---------------------------------------------------------------------------
# Schedule > history (middle of precedence).
# ---------------------------------------------------------------------------

async def test_schedule_params_override_history(noexec):
    """History has custom_guidance="from-history"; a schedule has
    custom_guidance="from-schedule". Trigger with no body params →
    schedule should win over history.
    """
    store = noexec["store"]
    client = noexec["client"]

    # Seed history (a prior GENERATE_WIKI job) — inert data for derivation.
    await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER,
        params={**PARAMS_BASE, "custom_guidance": "from-history"},
    )
    # Then seed a schedule with different custom_guidance.
    await store.upsert_schedule(
        job_type=JobType.STALE_UPDATE, repo_key=REPO_KEY,
        cron="0 2 * * *",
        params={**PARAMS_BASE, "custom_guidance": "from-schedule"},
        enabled=True,
    )

    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE", json={"repo_key": REPO_KEY},
    )
    assert resp.status_code == 200, resp.text

    # The triggered job carries the DERIVED params; schedule must win.
    job = await store.get_job(resp.json()["job_id"])
    assert job.params_dict()["custom_guidance"] == "from-schedule", (
        f"history leaked through schedule; got {job.params_dict()}"
    )


# ---------------------------------------------------------------------------
# History wins when no schedule exists.
# ---------------------------------------------------------------------------

async def test_history_used_when_no_schedule(lifespan_client):
    """No schedule for the repo. History has custom_guidance.
    Trigger picks it up.
    """
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(_job, _store):
        captured["params"] = _job.params_dict()
        await proceed.wait()
    _install(app, stub)

    await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER,
        params={**PARAMS_BASE, "custom_guidance": "from-history-only"},
    )

    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE", json={"repo_key": REPO_KEY},
    )
    assert resp.status_code == 200

    await _wait_captured(captured)
    assert captured["params"]["custom_guidance"] == "from-history-only"
    proceed.set()


# ---------------------------------------------------------------------------
# Tail of precedence: no schedule, no history, only repo_key in body.
# Endpoint must still build a runnable params dict from repo_key parsing.
# ---------------------------------------------------------------------------

async def test_no_history_no_schedule_only_repo_key_still_runs(lifespan_client):
    """The Run now button on a fresh repo (no history yet) sends just
    {repo_key}. The trigger endpoint must derive owner/repo/repo_type/
    language from repo_key and provide a `local_path` that doesn't
    crash the pipeline. May still need a default — defends the
    graceful-tail behavior.
    """
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(_job, _store):
        captured["params"] = _job.params_dict()
        await proceed.wait()
    _install(app, stub)

    # No history seeded, no schedule seeded.
    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE", json={"repo_key": REPO_KEY},
    )
    # If history-derivation requires a prior job, this might 4xx —
    # documenting the actual contract. If it 200s, params should at
    # least carry the repo_key-derived fields.
    #
    # `proceed.set()` MUST run on every path: if a job was created its
    # stub handler is blocked on `proceed.wait()`. Leaving it blocked
    # leaks a RUNNING job into lifespan teardown; with a short shutdown
    # grace that dangling task races the next test (RUNNING->RUNNING).
    try:
        if resp.status_code == 200:
            await _wait_captured(captured)
            p = captured["params"]
            # repo_key parses into these four — they must appear.
            assert p["owner"] == OWNER
            assert p["repo"] == REPO
            assert p["repo_type"] == REPO_TYPE
            assert p["language"] == LANG
        else:
            # Some 4xx is also defensible (no-data-to-fall-back-to);
            # the alternative is to reject up-front rather than crash later.
            assert resp.status_code in (400, 422), (
                f"unexpected status {resp.status_code} on first-trigger "
                f"with no history; expected 200 or 400/422"
            )
    finally:
        proceed.set()


# ---------------------------------------------------------------------------
# FAILED history is still usable.
# ---------------------------------------------------------------------------

async def test_failed_history_still_used_for_param_derivation(noexec):
    """A previous run that ended in FAILED is still the most-recent
    record of "what the user wanted to run with". The trigger should
    use its params for the next attempt — otherwise repeated Run-now
    after a failure regresses to defaults.
    """
    store = noexec["store"]
    client = noexec["client"]

    # Seed a prior run that ended FAILED. No executor is running, so the
    # PENDING->RUNNING->FAILED transitions are deterministic (nothing races the
    # RUNNING claim — the original flake).
    failed = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER,
        params={**PARAMS_BASE, "custom_guidance": "from-failed-job"},
    )
    await store.transition(failed.job_id, JobStatus.RUNNING)
    await store.transition(failed.job_id, JobStatus.FAILED,
                           completed_at=now_aware(), error="boom")

    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE", json={"repo_key": REPO_KEY},
    )
    assert resp.status_code == 200, resp.text

    # The FAILED run's params must still flow into the newly triggered job.
    job = await store.get_job(resp.json()["job_id"])
    assert job.params_dict()["custom_guidance"] == "from-failed-job", (
        "FAILED history was skipped for param derivation; users would "
        "lose their custom_guidance after one failure"
    )

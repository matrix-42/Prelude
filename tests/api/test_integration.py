"""End-to-end integration tests through the FastAPI lifespan.

These tests bring the real lifespan up via httpx ASGITransport(lifespan="on"),
exercising store + executor + scheduler + endpoints together. The wiki
handler is replaced with a stub that simulates the path we care about
(complete / fail / rate-limit) so we can drive the system without ever
touching `claude` CLI or git.
"""
from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from api.job_model import (
    JobStatus,
    JobType,
    PreludeJob,
    Priority,
    RateLimitError,
    TriggerType,
    make_repo_key,
    now_aware,
)


pytestmark = pytest.mark.integration


# Phase 4 E (no backward compat): HTTP-API integration tests carry a
# 5-part branch-aware repo_key because the perimeter rejects 4-part.
REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS_BASE = {
    "owner": "alice",
    "repo": "myrepo",
    "repo_type": "local",
    "language": "en",
    "local_path": "/tmp/x",
    "provider": PROVIDER,
    # Phase 3: branch is part of wiki identity.
    "branch": "main",
}


@pytest.fixture
async def lifespan_client(monkeypatch):
    """An ASGI client with the FastAPI lifespan running.

    Patches DEQUEUE_IDLE_SLEEP_SECONDS to 0.02s so the executor's idle
    polling doesn't dominate the test runtime.

    The handler registry is fully reset around each test to avoid bleed
    between tests that install different stubs.
    """
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    from api import jobs as jobs_pkg
    snapshot = dict(jobs_pkg.JOB_HANDLERS)
    yield_value: dict = {}

    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver",
    ) as c:
        # Trigger lifespan startup.
        async with app.router.lifespan_context(app):
            yield_value["client"] = c
            yield_value["app"] = app
            yield yield_value

    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


def _install_handler(app, handler):
    """Replace the GENERATE_WIKI handler on the running app."""
    from api import jobs as jobs_pkg
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = handler


# ---------------------------------------------------------------------------
# Happy path: create → run → complete
# ---------------------------------------------------------------------------

async def test_post_generate_creates_job_then_completes(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    completed_jobs: list[str] = []

    async def stub(job: PreludeJob, store):
        completed_jobs.append(job.job_id)
    _install_handler(app, stub)

    resp = await client.post("/api/wiki/generate", json=PARAMS_BASE)
    assert resp.status_code == 200
    job_id = resp.json()["job_id"]

    # Poll for completion via the new endpoint.
    for _ in range(100):
        await asyncio.sleep(0.05)
        detail = await client.get(f"/api/jobs/{job_id}")
        if detail.json()["status"] == "COMPLETED":
            break
    assert detail.json()["status"] == "COMPLETED"
    assert job_id in completed_jobs


# ---------------------------------------------------------------------------
# Idempotency: 200 same params, 409 different
# ---------------------------------------------------------------------------

async def test_post_generate_same_params_returns_existing(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(job, store):
        started.set()
        await proceed.wait()  # keep the job in RUNNING state
    _install_handler(app, stub)

    a = await client.post("/api/wiki/generate", json=PARAMS_BASE)
    assert a.status_code == 200
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post("/api/wiki/generate", json=PARAMS_BASE)
    assert b.status_code == 200
    assert b.json()["job_id"] == a.json()["job_id"]

    proceed.set()


async def test_post_generate_different_params_returns_409(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(job, store):
        started.set()
        await proceed.wait()
    _install_handler(app, stub)

    a = await client.post("/api/wiki/generate", json=PARAMS_BASE)
    assert a.status_code == 200
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post("/api/wiki/generate", json={
        **PARAMS_BASE, "custom_guidance": "focus on auth",
    })
    assert b.status_code == 409
    detail = b.json()["detail"]
    assert detail["error"] == "idempotency_conflict"
    assert detail["existing_job_id"] == a.json()["job_id"]

    proceed.set()


# ---------------------------------------------------------------------------
# Rate-limit resume end-to-end
# ---------------------------------------------------------------------------

async def test_rate_limit_resume_via_scheduler(lifespan_client):
    """Job hits rate limit → RATE_LIMITED → scheduler promotes after retry_at
    → handler runs again → COMPLETED."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    attempts = {"count": 0}

    async def flaky(job, store):
        attempts["count"] += 1
        if attempts["count"] == 1:
            await store.update_resume_context(job.job_id, {"current_module": "m"})
            raise RateLimitError(
                # Past retry_at so the scheduler picks it up immediately
                # on the next tick rather than waiting an hour.
                retry_at=now_aware() + timedelta(seconds=-1),
                scope="provider", provider=PROVIDER, message="overloaded",
            )
        # Second attempt: complete normally.
    _install_handler(app, flaky)

    resp = await client.post("/api/wiki/generate", json=PARAMS_BASE)
    job_id = resp.json()["job_id"]

    # Drive the scheduler manually to avoid the 30s default tick.
    from api.job_scheduler import JobScheduler
    store = app.state.store
    sched = JobScheduler(store)

    # Wait for the first attempt to land us in RATE_LIMITED.
    for _ in range(200):
        await asyncio.sleep(0.05)
        j = await store.get_job(job_id)
        if j.status == JobStatus.RATE_LIMITED:
            break
    assert j.status == JobStatus.RATE_LIMITED

    # Promote and let the executor pick it up.
    await sched._promote_rate_limited()

    for _ in range(200):
        await asyncio.sleep(0.05)
        j = await store.get_job(job_id)
        if j.status == JobStatus.COMPLETED:
            break
    assert j.status == JobStatus.COMPLETED
    assert attempts["count"] == 2


# ---------------------------------------------------------------------------
# Manual cancel via DELETE
# ---------------------------------------------------------------------------

async def test_delete_cancels_running_job(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()

    async def stuck(job, store):
        started.set()
        await asyncio.sleep(60)  # will be cancelled
    _install_handler(app, stuck)

    resp = await client.post("/api/wiki/generate", json=PARAMS_BASE)
    job_id = resp.json()["job_id"]
    await asyncio.wait_for(started.wait(), timeout=2.0)

    cancel = await client.delete(f"/api/wiki/jobs/{job_id}")
    assert cancel.status_code == 200

    for _ in range(200):
        await asyncio.sleep(0.02)
        detail = await client.get(f"/api/jobs/{job_id}")
        if detail.json()["status"] == "CANCELLED":
            break
    assert detail.json()["status"] == "CANCELLED"


# ---------------------------------------------------------------------------
# Schedules endpoint
# ---------------------------------------------------------------------------

async def test_schedules_list_and_update(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    # Seed one.
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 1 * * 0", params=PARAMS_BASE, enabled=True,
    )
    resp = await client.get("/api/schedules")
    assert resp.status_code == 200
    listed = resp.json()
    assert len(listed) == 1
    assert listed[0]["cron"] == "0 1 * * 0"
    assert listed[0]["enabled"] is True

    upd = await client.put(
        f"/api/schedules/GENERATE_WIKI/{REPO}",
        json={"cron": "0 2 * * 0", "enabled": False},
    )
    assert upd.status_code == 200

    listed2 = (await client.get("/api/schedules")).json()
    assert listed2[0]["cron"] == "0 2 * * 0"
    assert listed2[0]["enabled"] is False


# ---------------------------------------------------------------------------
# DELETE /api/schedules/{type}/{repo} (slice 12c)
# ---------------------------------------------------------------------------

async def test_delete_schedule_removes_row(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 1 * * 0", params=PARAMS_BASE, enabled=True,
    )
    resp = await client.delete(f"/api/schedules/GENERATE_WIKI/{REPO}")
    assert resp.status_code == 200
    assert resp.json() == {"status": "deleted"}

    listed = (await client.get("/api/schedules")).json()
    assert listed == []


async def test_delete_unknown_schedule_returns_404(lifespan_client):
    client = lifespan_client["client"]
    resp = await client.delete(f"/api/schedules/GENERATE_WIKI/{REPO}")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# POST /api/jobs/trigger/{type} (slice 12c)
# ---------------------------------------------------------------------------

async def test_trigger_unknown_job_type_returns_400(lifespan_client):
    client = lifespan_client["client"]
    resp = await client.post(
        "/api/jobs/trigger/NONSENSE",
        json={"repo_key": REPO},
    )
    assert resp.status_code == 400
    assert "NONSENSE" in resp.json()["detail"]


async def test_trigger_creates_HIGH_priority_MANUAL_job(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    # Stub handler so the executor doesn't actually run anything heavy.
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(job, store):
        started.set()
        await proceed.wait()
    _install_handler(app, stub)

    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": REPO, "params": PARAMS_BASE},
    )
    assert resp.status_code == 200
    job_id = resp.json()["job_id"]

    detail = (await client.get(f"/api/jobs/{job_id}")).json()
    assert detail["trigger"] == "MANUAL"
    assert detail["priority"] == 1   # HIGH

    proceed.set()


async def test_trigger_idempotent_on_active_job(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(job, store):
        started.set()
        await proceed.wait()
    _install_handler(app, stub)

    a = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": REPO, "params": PARAMS_BASE},
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": REPO, "params": PARAMS_BASE},
    )
    assert b.status_code == 200
    assert b.json()["job_id"] == a.json()["job_id"]

    proceed.set()


async def test_trigger_merges_saved_schedule_params(lifespan_client):
    """Body params are merged on top of the schedule's saved params.
    Body wins on conflict."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    # Seed a schedule with default params.
    await app.state.store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * *",
        params={**PARAMS_BASE, "custom_guidance": "from schedule"},
        enabled=True,
    )

    captured: dict = {}
    proceed = asyncio.Event()

    async def stub(job, store):
        captured["params"] = job.params_dict()
        await proceed.wait()
    _install_handler(app, stub)

    # Trigger with body params overriding custom_guidance.
    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": REPO,
              "params": {"custom_guidance": "from body"}},
    )
    assert resp.status_code == 200

    # Wait for the handler to capture params.
    for _ in range(40):
        await asyncio.sleep(0.05)
        if "params" in captured:
            break

    assert captured["params"]["custom_guidance"] == "from body"
    # Schedule params still merged in.
    assert captured["params"]["repo"] == "myrepo"

    proceed.set()


async def test_trigger_after_failed_job_preserves_params(lifespan_client):
    """The UI Retry action (POST /api/jobs/trigger/GENERATE_WIKI {repo_key})
    on a FAILED job recreates the original params IN THE COMMON CASE: the
    failed job is the newest history row and no saved schedule exists.

    Scope honesty (codex CR-001): Retry is NOT source-job-specific today —
    the trigger reconstructs params from the NEWEST job for the repo_key
    (any type) and a saved schedule's params override history. Retrying an
    older job, or retrying with a diverged schedule, can produce different
    params; see test_trigger_schedule_overrides_failed_job_history which
    pins that precedence. Making Retry source-specific is a tracked
    follow-up. Permanent form of the 2026-07-16 poison-pill experiment's
    A5 assertion (subfolder omitted — it re-keys identity; covered by the
    subfolder e2e suite)."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    full_params = {
        **PARAMS_BASE,
        "excluded_dirs": "docs",
        "custom_guidance": "MARKER-A5",
    }

    # Original job dies (handler raises → executor routes to FAILED).
    async def failing_stub(job, store):
        raise RuntimeError("poison_pill")
    _install_handler(app, failing_stub)

    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER, params=full_params,
    )
    for _ in range(80):
        await asyncio.sleep(0.05)
        if (await store.get_job(job.job_id)).status == JobStatus.FAILED:
            break
    original = await store.get_job(job.job_id)
    assert original.status == JobStatus.FAILED

    # Retry: capture the new job's effective params.
    captured: dict = {}
    proceed = asyncio.Event()

    async def capturing_stub(j, s):
        captured["params"] = j.params_dict()
        captured["job_id"] = j.job_id
        await proceed.wait()
    _install_handler(app, capturing_stub)

    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI", json={"repo_key": REPO},
    )
    assert resp.status_code == 200
    new_job_id = resp.json()["job_id"]
    assert new_job_id != job.job_id

    for _ in range(80):
        await asyncio.sleep(0.05)
        if "params" in captured:
            break
    assert captured["job_id"] == new_job_id

    # Param fidelity — the experiment's core claim, field by field.
    for field in ("branch", "excluded_dirs", "custom_guidance", "local_path",
                  "language", "repo_type", "owner", "repo"):
        assert captured["params"].get(field) == full_params.get(field), field

    # The FAILED original is immutable — Retry created a sibling, not a
    # resurrection.
    assert (await store.get_job(job.job_id)).status == JobStatus.FAILED

    proceed.set()


async def test_trigger_schedule_overrides_failed_job_history(lifespan_client):
    """Pins CURRENT merge precedence (codex CR-001): a saved schedule's
    params OVERRIDE the failed job's history params on Retry. This is a
    known product limitation (Retry is repo-scoped, not source-job-scoped);
    if Retry is ever made source-specific, this test must be consciously
    updated — do not silently change the precedence."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    async def failing_stub(job, store):
        raise RuntimeError("boom")
    _install_handler(app, failing_stub)
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER,
        params={**PARAMS_BASE, "custom_guidance": "from history"},
    )
    for _ in range(80):
        await asyncio.sleep(0.05)
        if (await store.get_job(job.job_id)).status == JobStatus.FAILED:
            break

    await app.state.store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * *",
        params={**PARAMS_BASE, "custom_guidance": "from schedule"},
        enabled=True,
    )

    captured: dict = {}
    proceed = asyncio.Event()

    async def capturing_stub(j, s):
        captured["params"] = j.params_dict()
        await proceed.wait()
    _install_handler(app, capturing_stub)

    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI", json={"repo_key": REPO},
    )
    assert resp.status_code == 200
    for _ in range(80):
        await asyncio.sleep(0.05)
        if "params" in captured:
            break
    # Schedule wins over the failed job's history — current behavior.
    assert captured["params"]["custom_guidance"] == "from schedule"

    proceed.set()

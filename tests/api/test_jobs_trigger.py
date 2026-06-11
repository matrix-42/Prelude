"""IMPL-side smoke tests for POST /api/jobs/trigger/{job_type}.

Pins the contract the UI's "Run now" + "Force rebuild" buttons rely on:
- 400 on unknown job_type
- 200 + {job_id, status} on valid trigger
- 409 on idempotency conflict
- params merged from saved schedule + body, body wins on conflict
- HIGH priority + MANUAL trigger by default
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
)


pytestmark = pytest.mark.integration


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"
BRANCH = "main"
PROVIDER = "claude-code-subscription"
# Phase 4 E (no backward compat): HTTP trigger requires 5-part keys.
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
PARAMS_BASE = {
    "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
    "language": LANG, "local_path": "/tmp/x",
    "provider": PROVIDER,
    # Phase 3: branch is part of wiki identity.
    "branch": "main",
}


@pytest.fixture
async def lifespan_client(monkeypatch):
    """ASGI client with the FastAPI lifespan running."""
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


def _install(app, fn):
    from api import jobs as jobs_pkg
    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = fn
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = fn


async def test_unknown_job_type_returns_400(lifespan_client):
    client = lifespan_client["client"]
    resp = await client.post("/api/jobs/trigger/MADE_UP",
                             json={"repo_key": REPO_KEY})
    assert resp.status_code == 400
    assert "MADE_UP" in resp.json()["detail"]


async def test_unhandled_job_type_returns_400(lifespan_client):
    """A registered enum value with no handler also rejects."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    # Drop the GENERATE_WIKI handler to force the "no handler" path.
    from api import jobs as jobs_pkg
    saved = jobs_pkg.JOB_HANDLERS.pop(JobType.GENERATE_WIKI, None)
    try:
        resp = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                                 json={"repo_key": REPO_KEY,
                                       "params": PARAMS_BASE})
        assert resp.status_code == 400
        assert "no registered handler" in resp.json()["detail"]
    finally:
        if saved is not None:
            jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = saved


async def test_trigger_creates_HIGH_MANUAL_job(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(_job, _store):
        started.set()
        await proceed.wait()
    _install(app, stub)

    resp = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                             json={"repo_key": REPO_KEY, "params": PARAMS_BASE})
    assert resp.status_code == 200
    body = resp.json()
    assert "job_id" in body
    assert body["status"] == "pending"

    detail = (await client.get(f"/api/jobs/{body['job_id']}")).json()
    assert detail["trigger"] == "MANUAL"
    assert detail["priority"] == int(Priority.HIGH)

    proceed.set()


async def test_trigger_idempotent_returns_existing(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(_job, _store):
        started.set()
        await proceed.wait()
    _install(app, stub)

    a = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                          json={"repo_key": REPO_KEY, "params": PARAMS_BASE})
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                          json={"repo_key": REPO_KEY, "params": PARAMS_BASE})
    assert b.status_code == 200
    assert b.json()["job_id"] == a.json()["job_id"]
    proceed.set()


async def test_trigger_different_params_returns_409(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    started = asyncio.Event()
    proceed = asyncio.Event()

    async def stub(_job, _store):
        started.set()
        await proceed.wait()
    _install(app, stub)

    a = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                          json={"repo_key": REPO_KEY, "params": PARAMS_BASE})
    await asyncio.wait_for(started.wait(), timeout=2.0)

    b = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                          json={"repo_key": REPO_KEY,
                                "params": {**PARAMS_BASE,
                                           "custom_guidance": "different"}})
    assert b.status_code == 409
    detail = b.json()["detail"]
    assert detail["error"] == "idempotency_conflict"
    assert detail["existing_job_id"] == a.json()["job_id"]
    proceed.set()


async def test_trigger_with_only_repo_key_derives_params_from_history(lifespan_client):
    """User-reported bug: AutoUpdateCard's Run now and FullRegenModal's
    confirm POST `{repo_key}` only — no params. The trigger endpoint
    must produce a runnable params dict from saved schedule, prior job
    history, and repo_key parsing — not return Pydantic validation
    errors from a handler-deep failure mode.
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

    # Seed history: a prior job with the full onboarding params.
    full_params = {
        **PARAMS_BASE,
        "custom_guidance": "from history",
        "excluded_dirs": "vendor",
    }
    await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER, params=full_params,
    )

    # Trigger with bare body — only repo_key.
    resp = await client.post(
        "/api/jobs/trigger/STALE_UPDATE",
        json={"repo_key": REPO_KEY},
    )
    assert resp.status_code == 200, resp.text
    job_id = resp.json()["job_id"]

    # Wait briefly for the executor to pick up and call our stub.
    for _ in range(60):
        await asyncio.sleep(0.05)
        if "params" in captured:
            break
    assert "params" in captured, "stub never ran"

    p = captured["params"]
    # Derived from repo_key:
    assert p["owner"] == "alice"
    assert p["repo"] == "myrepo"
    assert p["repo_type"] == "local"
    assert p["language"] == "en"
    # Pulled from history:
    assert p["local_path"] == "/tmp/x"
    assert p["custom_guidance"] == "from history"
    assert p["excluded_dirs"] == "vendor"
    # Provider default:
    assert p["provider"] == PROVIDER

    proceed.set()

    # And separately verify the detail endpoint returns a non-empty params.
    detail = (await client.get(f"/api/jobs/{job_id}")).json()
    assert detail["params"]["local_path"] == "/tmp/x"


async def test_trigger_priority_override(lifespan_client):
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    proceed = asyncio.Event()

    async def stub(_job, _store):
        await proceed.wait()
    _install(app, stub)

    resp = await client.post("/api/jobs/trigger/GENERATE_WIKI",
                             json={"repo_key": REPO_KEY,
                                   "params": PARAMS_BASE,
                                   "priority": "URGENT"})
    assert resp.status_code == 200
    detail = (await client.get(f"/api/jobs/{resp.json()['job_id']}")).json()
    assert detail["priority"] == int(Priority.URGENT)
    proceed.set()

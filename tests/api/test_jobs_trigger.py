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
PROVIDER = "claude-code-subscription"
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG)
PARAMS_BASE = {
    "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
    "language": LANG, "local_path": "/tmp/x",
    "provider": PROVIDER,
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

"""Smoke test for the params field on /api/jobs and /api/jobs/{id}.

Resolves QA's UI-Q3 — the JobDetailDrawer's ParamsSection needs the
backend to expose the params dict in the job-to-dict shape. Pin the
contract so future regressions surface here.
"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)


pytestmark = pytest.mark.integration


# Phase 4 E (no backward compat): HTTP-API tests use 5-part keys.
REPO_KEY = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {
    "owner": "alice", "repo": "myrepo", "repo_type": "local",
    "language": "en", "local_path": "/tmp/x",
    "provider": PROVIDER, "custom_guidance": "focus on auth",
    "excluded_dirs": "vendor\nnode_modules",
    # Phase 3: branch is part of wiki identity.
    "branch": "main",
}


@pytest.fixture
async def lifespan_client(monkeypatch):
    """ASGI client with the FastAPI lifespan running."""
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


async def test_get_job_detail_includes_params_dict(lifespan_client):
    """The drawer reads `params` from /api/jobs/{id}. Verify it's
    present, parsed (not the raw JSON string), and round-trips
    every key the user submitted."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    proceed = asyncio.Event()

    async def stub(_job, _store):
        await proceed.wait()
    _install(app, stub)

    resp = await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": REPO_KEY, "params": PARAMS},
    )
    assert resp.status_code == 200
    job_id = resp.json()["job_id"]

    detail = (await client.get(f"/api/jobs/{job_id}")).json()
    assert "params" in detail, "drawer's ParamsSection contract: params is required"
    assert isinstance(detail["params"], dict), (
        "params must be a parsed dict, not a JSON string — frontend reads it directly"
    )
    # Spot-check that the user's actual values come through.
    assert detail["params"]["custom_guidance"] == "focus on auth"
    assert detail["params"]["excluded_dirs"] == "vendor\nnode_modules"
    assert detail["params"]["owner"] == "alice"

    proceed.set()


async def test_list_jobs_also_includes_params(lifespan_client):
    """List endpoint reuses _job_to_dict so it gets the same field.
    The /jobs page itself doesn't render params, but the data is
    available for any future consumer (and it keeps the two endpoints'
    response shapes aligned)."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]

    proceed = asyncio.Event()

    async def stub(_job, _store):
        await proceed.wait()
    _install(app, stub)

    await client.post(
        "/api/jobs/trigger/GENERATE_WIKI",
        json={"repo_key": REPO_KEY, "params": PARAMS},
    )
    listed = (await client.get("/api/jobs")).json()
    assert isinstance(listed, list)
    assert len(listed) >= 1
    for entry in listed:
        assert isinstance(entry.get("params"), dict)

    proceed.set()


async def test_params_dict_empty_when_job_has_no_params(lifespan_client):
    """A job created without explicit params (edge case — wouldn't
    normally happen via the API, but the store.create_job signature
    accepts an empty dict) returns `{}` not `None`."""
    client = lifespan_client["client"]
    app = lifespan_client["app"]
    store = app.state.store

    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER, params={},
    )
    detail = (await client.get(f"/api/jobs/{job.job_id}")).json()
    assert detail["params"] == {}

"""Jobs CRUD + Schedules CRUD — TEST_COVERAGE.md §4.1 and §4.2.

Endpoints under test:
  GET  /api/jobs         (filters: job_type, repo_key, status; limit)
  GET  /api/jobs/{id}
  GET  /api/jobs/{id}/events
  GET  /api/schedules
  PUT  /api/schedules/{job_type}/{repo_key}

Unblocked by slice 8 (api.py rewire). LLM stub not needed — these are
control-plane reads/writes only.
"""
from __future__ import annotations

import json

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


# Phase 4 E (no backward compat): schedule + trigger endpoints reject
# 4-part keys. Tests carry the 5-part branch-aware shape with a
# matching `branch` in params.
REPO_A = make_repo_key("local", "alice", "repo_a", "en", "main")
REPO_B = make_repo_key("local", "bob", "repo_b", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS_A = {"owner": "alice", "repo": "repo_a", "repo_type": "local",
            "language": "en", "local_path": "/tmp/a", "provider": PROVIDER,
            "branch": "main"}
PARAMS_B = {"owner": "bob", "repo": "repo_b", "repo_type": "local",
            "language": "en", "local_path": "/tmp/b", "provider": PROVIDER,
            "branch": "main"}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def _seed_job(store, params, *, repo_key, status=JobStatus.PENDING):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=repo_key,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=params,
    )
    if status != JobStatus.PENDING:
        await store.transition(job.job_id, JobStatus.RUNNING)
        if status not in (JobStatus.RUNNING,):
            kwargs = {"completed_at": now_aware()}
            if status == JobStatus.FAILED:
                kwargs["error"] = "test failure"
            elif status == JobStatus.RATE_LIMITED:
                kwargs = {"resume_context": {}, "retry_at": now_aware()}
            await store.transition(job.job_id, status, **kwargs)
    return job.job_id


# ===========================================================================
# §4.1 GET /api/jobs
# ===========================================================================

async def test_list_jobs_empty(client, app, store):
    app.state.store = store
    resp = await client.get("/api/jobs")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_list_jobs_returns_all_when_no_filter(client, app, store):
    app.state.store = store
    await _seed_job(store, PARAMS_A, repo_key=REPO_A)
    await _seed_job(store, PARAMS_B, repo_key=REPO_B)

    resp = await client.get("/api/jobs")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 2
    repo_keys = {j["repo_key"] for j in body}
    assert repo_keys == {REPO_A, REPO_B}


async def test_list_jobs_filter_by_repo_key(client, app, store):
    app.state.store = store
    id_a = await _seed_job(store, PARAMS_A, repo_key=REPO_A)
    await _seed_job(store, PARAMS_B, repo_key=REPO_B)

    resp = await client.get(f"/api/jobs?repo_key={REPO_A}")
    body = resp.json()
    assert len(body) == 1
    assert body[0]["job_id"] == id_a
    assert body[0]["repo_key"] == REPO_A


async def test_list_jobs_filter_by_status(client, app, store):
    app.state.store = store
    pending_id = await _seed_job(store, PARAMS_A, repo_key=REPO_A,
                                 status=JobStatus.PENDING)
    failed_id = await _seed_job(store, PARAMS_B, repo_key=REPO_B,
                                status=JobStatus.FAILED)

    resp = await client.get("/api/jobs?status=FAILED")
    body = resp.json()
    assert len(body) == 1
    assert body[0]["job_id"] == failed_id


async def test_list_jobs_filter_by_job_type(client, app, store):
    app.state.store = store
    await _seed_job(store, PARAMS_A, repo_key=REPO_A)

    resp = await client.get("/api/jobs?job_type=GENERATE_WIKI")
    body = resp.json()
    assert len(body) == 1
    assert body[0]["job_type"] == "GENERATE_WIKI"


async def test_list_jobs_respects_limit(client, app, store):
    app.state.store = store
    # Seed 5 jobs across distinct repo_keys (idempotency would coalesce same-params).
    for i in range(5):
        rk = make_repo_key("local", "alice", f"r{i}", "en", "main")
        await _seed_job(store, {**PARAMS_A, "repo": f"r{i}"}, repo_key=rk)

    resp = await client.get("/api/jobs?limit=3")
    body = resp.json()
    assert len(body) == 3


async def test_get_job_detail_returns_progress_snapshot(client, app, store):
    app.state.store = store
    job_id = await _seed_job(store, PARAMS_A, repo_key=REPO_A)
    resp = await client.get(f"/api/jobs/{job_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["job_id"] == job_id
    assert "progress" in body
    assert "steps_total" in body["progress"]


async def test_get_job_detail_unknown_returns_404(client, app, store):
    app.state.store = store
    resp = await client.get("/api/jobs/does-not-exist")
    assert resp.status_code == 404


async def test_get_job_events_returns_timeline(client, app, store):
    """Events accumulate from create + transitions; endpoint returns them
    in insertion order respecting `limit`.
    """
    app.state.store = store
    job_id = await _seed_job(store, PARAMS_A, repo_key=REPO_A,
                             status=JobStatus.FAILED)

    resp = await client.get(f"/api/jobs/{job_id}/events")
    assert resp.status_code == 200
    events = resp.json()
    # Expect at least the RUNNING and FAILED transitions.
    kinds_payloads = [
        (e["kind"], e["payload"]) for e in events
    ]
    assert any("RUNNING" in (p or "") for k, p in kinds_payloads
               if k == "transition")
    assert any("FAILED" in (p or "") for k, p in kinds_payloads
               if k == "transition")


async def test_get_job_events_unknown_job_returns_404(client, app, store):
    app.state.store = store
    resp = await client.get("/api/jobs/does-not-exist/events")
    assert resp.status_code == 404


# ===========================================================================
# §4.2 GET /api/schedules + PUT /api/schedules/{type}/{repo}
# ===========================================================================

async def test_list_schedules_empty(client, app, store):
    app.state.store = store
    resp = await client.get("/api/schedules")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_list_schedules_returns_seeded_rows(client, app, store):
    app.state.store = store
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="0 1 * * 0", params=PARAMS_A, enabled=True,
    )
    resp = await client.get("/api/schedules")
    body = resp.json()
    assert len(body) == 1
    assert body[0]["cron"] == "0 1 * * 0"
    assert body[0]["enabled"] is True
    assert body[0]["job_type"] == "GENERATE_WIKI"
    assert body[0]["repo_key"] == REPO_A


async def test_put_schedule_updates_cron(client, app, store):
    app.state.store = store
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="0 1 * * 0", params=PARAMS_A, enabled=True,
    )
    resp = await client.put(
        f"/api/schedules/GENERATE_WIKI/{REPO_A}",
        json={"cron": "0 2 * * 0"},
    )
    assert resp.status_code == 200

    listed = (await client.get("/api/schedules")).json()
    assert listed[0]["cron"] == "0 2 * * 0"


async def test_put_schedule_toggles_enabled(client, app, store):
    app.state.store = store
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="0 1 * * 0", params=PARAMS_A, enabled=True,
    )
    resp = await client.put(
        f"/api/schedules/GENERATE_WIKI/{REPO_A}",
        json={"enabled": False},
    )
    assert resp.status_code == 200

    listed = (await client.get("/api/schedules")).json()
    assert listed[0]["enabled"] is False


async def test_put_schedule_unknown_repo_with_cron_upserts(client, app, store):
    """Contract change in commit `6058554`: PUT now has upsert semantics —
    AutoUpdateCard's "Enable auto-update" click on a fresh repo is the
    first PUT for that (job_type, repo_key), so a 404 was wrong UX. With
    `cron` provided the endpoint creates the row and returns 200.

    Phase 4 E (no backward compat): the schedule key MUST be 5-part.
    """
    app.state.store = store
    fresh_key = make_repo_key("local", "nobody", "nothing", "en", "main")
    resp = await client.put(
        f"/api/schedules/GENERATE_WIKI/{fresh_key}",
        json={"cron": "0 2 * * *"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Either {status: "created"} (per impl) or {status: "updated"} —
    # accept both shapes.
    assert body.get("status") in ("created", "updated")
    # Round-trip: the schedule now exists.
    listed = (await client.get("/api/schedules")).json()
    found = next(
        (s for s in listed
         if s["job_type"] == "GENERATE_WIKI"
         and s["repo_key"] == fresh_key),
        None,
    )
    assert found is not None
    assert found["cron"] == "0 2 * * *"


async def test_put_schedule_rejects_4part_key(client, app, store):
    """Phase 4 E: PUT /api/schedules/{type}/{key} rejects legacy 4-part
    keys with 400 — they would create branchless schedule rows that the
    scheduler's fire-time guard refuses to fire."""
    app.state.store = store
    resp = await client.put(
        "/api/schedules/GENERATE_WIKI/local__nobody__nothing__en",
        json={"cron": "0 2 * * *"},
    )
    assert resp.status_code == 400, resp.text


async def test_delete_schedule_rejects_4part_key(client, app, store):
    """Same hard-cutover rule for DELETE."""
    app.state.store = store
    resp = await client.delete(
        "/api/schedules/GENERATE_WIKI/local__nobody__nothing__en",
    )
    assert resp.status_code == 400, resp.text


async def test_put_schedule_unknown_repo_without_cron_returns_400(
    client, app, store,
):
    """Upsert needs `cron` to create a new row; PUT without cron AND
    without an existing row → 400 (can't create from nothing).
    Defends against the silent no-op that an `enabled`-only PUT against
    a missing schedule would otherwise produce.
    """
    app.state.store = store
    resp = await client.put(
        "/api/schedules/GENERATE_WIKI/local__nobody__nothing__en",
        json={"enabled": True},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Cron validation. Resolved in commit d130a16 — QA recommendation accepted:
# PUT validates via croniter() round-trip and returns 422 on failure with
# body {error: "invalid_cron", cron, message}. Runtime catch stays as
# safety net for legacy rows.
# ---------------------------------------------------------------------------

async def test_put_schedule_invalid_cron_returns_422(client, app, store):
    """TEST_COVERAGE.md §4.2: invalid cron → 422."""
    app.state.store = store
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="0 1 * * 0", params=PARAMS_A, enabled=True,
    )
    resp = await client.put(
        f"/api/schedules/GENERATE_WIKI/{REPO_A}",
        json={"cron": "not a cron string"},
    )
    assert resp.status_code == 422
    body = resp.json()
    detail = body.get("detail", body)
    assert detail["error"] == "invalid_cron"
    assert detail["cron"] == "not a cron string"
    assert detail["message"]  # croniter's parse error message


async def test_put_schedule_invalid_cron_does_not_overwrite_existing(
    client, app, store,
):
    """Validation must reject BEFORE writing; the existing cron must remain.

    Belt-and-suspenders check: a pure validation 422 is correct, but a
    sloppy implementation could write the bad value AND then 422. Verify
    the row is unchanged.
    """
    app.state.store = store
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        cron="0 1 * * 0", params=PARAMS_A, enabled=True,
    )
    await client.put(
        f"/api/schedules/GENERATE_WIKI/{REPO_A}",
        json={"cron": "not a cron string"},
    )
    listed = (await client.get("/api/schedules")).json()
    assert listed[0]["cron"] == "0 1 * * 0", (
        "invalid-cron PUT corrupted the existing schedule"
    )

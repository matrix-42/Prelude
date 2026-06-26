"""G2 — GET /api/jobs/{id}/events response shape and ordering.

The events table is the audit-trail substrate for the JobDetailDrawer
timeline. Per IMPL gap report: kind values + ordering + limit param +
404 unknown were never asserted at the HTTP layer.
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


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x", "provider": PROVIDER}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def _job_through_running_completed(store) -> str:
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(job.job_id, JobStatus.COMPLETED,
                           completed_at=now_aware())
    return job.job_id


# ---------------------------------------------------------------------------
# Shape: each entry has id, ts, kind, payload.
# ---------------------------------------------------------------------------

async def test_events_returns_array_of_event_objects(client, app, store):
    app.state.store = store
    job_id = await _job_through_running_completed(store)
    resp = await client.get(f"/api/jobs/{job_id}/events")
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list)
    assert len(body) >= 2  # at least RUNNING + COMPLETED transitions
    for evt in body:
        assert set(evt.keys()) >= {"id", "ts", "kind", "payload"}


# ---------------------------------------------------------------------------
# Ordering: insertion order (ascending by id), matching what the timeline
# UI renders top-down chronological.
# ---------------------------------------------------------------------------

async def test_events_ordered_by_insertion(client, app, store):
    app.state.store = store
    job_id = await _job_through_running_completed(store)
    body = (await client.get(f"/api/jobs/{job_id}/events")).json()
    ids = [evt["id"] for evt in body]
    assert ids == sorted(ids)


# ---------------------------------------------------------------------------
# Kind values: 'transition' for status moves; payload is JSON-encoded
# string with from/to keys.
# ---------------------------------------------------------------------------

async def test_events_kind_transition_payload_shape(client, app, store):
    app.state.store = store
    job_id = await _job_through_running_completed(store)
    body = (await client.get(f"/api/jobs/{job_id}/events")).json()
    transitions = [e for e in body if e["kind"] == "transition"]
    assert transitions, "no transition events emitted for a RUNNING→COMPLETED job"
    for t in transitions:
        # payload may be a JSON string per the wire format; try to parse.
        payload = t["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        assert "from" in payload and "to" in payload, payload


# ---------------------------------------------------------------------------
# limit param: respects the cap.
# ---------------------------------------------------------------------------

async def test_events_respects_limit(client, app, store):
    app.state.store = store
    job_id = await _job_through_running_completed(store)
    # Drive a few extra transitions to make limit meaningful.
    # Already have at least PENDING, RUNNING, COMPLETED transitions.
    # Now generate progress events.
    from api.job_model import JobProgress
    for i in range(5):
        await store.update_progress(
            job_id, JobProgress(steps_total=8, steps_done=i,
                                current_step=f"step-{i}"),
        )

    full = (await client.get(f"/api/jobs/{job_id}/events")).json()
    capped = (await client.get(f"/api/jobs/{job_id}/events?limit=2")).json()
    assert len(capped) == 2
    assert len(capped) < len(full)


# ---------------------------------------------------------------------------
# 404 for unknown.
# ---------------------------------------------------------------------------

async def test_events_unknown_job_returns_404(client, app, store):
    app.state.store = store
    resp = await client.get("/api/jobs/does-not-exist/events")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Rollback events appear when the executor's drain race triggers
# JobStore.rollback_dequeue (slice 5ebff6b).
# ---------------------------------------------------------------------------

async def test_events_includes_rollback_kind_when_rollback_dequeue_called(
    client, app, store,
):
    """Defends slice 5ebff6b's audit trail. If a future refactor stops
    writing the `rollback` event, the JobDetailDrawer's timeline loses
    visibility into the drain-race recovery path.
    """
    app.state.store = store
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.rollback_dequeue(job.job_id)

    body = (await client.get(f"/api/jobs/{job.job_id}/events")).json()
    rollbacks = [e for e in body if e["kind"] == "rollback"]
    assert rollbacks, "rollback_dequeue did not emit a 'rollback' event"

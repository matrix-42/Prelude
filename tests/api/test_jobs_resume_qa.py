"""G1 — POST /api/jobs/{id}/resume direct coverage.

Distinct from scheduler auto-promotion: this is the manual user-driven path
("Resume" button on a RATE_LIMITED job in the JobDetailDrawer). The route
flips RATE_LIMITED → PENDING(URGENT) immediately, bypassing the retry_at gate.

Per IMPL gap report 2026-04-29 (commit 393cdd9 entry §"Remaining test gaps").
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


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def _make_rate_limited_job(store, *, retry_at=None):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED,
        resume_context={"current_module": "m"},
        retry_at=retry_at or (now_aware() + timedelta(hours=1)),
    )
    return job.job_id


async def test_resume_rate_limited_job_returns_pending(client, app, store):
    """RATE_LIMITED → PENDING with priority=URGENT, retry_at cleared so
    `dequeue_next` picks it up immediately.
    """
    app.state.store = store
    job_id = await _make_rate_limited_job(store)

    resp = await client.post(f"/api/jobs/{job_id}/resume")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"

    refreshed = await store.get_job(job_id)
    assert refreshed.status == JobStatus.PENDING
    assert refreshed.priority == Priority.URGENT
    # retry_at cleared so the job is dequeueable now.
    assert refreshed.retry_at is None


async def test_resume_unknown_job_returns_404(client, app, store):
    app.state.store = store
    resp = await client.post("/api/jobs/does-not-exist/resume")
    assert resp.status_code == 404


async def test_resume_pending_job_returns_409(client, app, store):
    """Only RATE_LIMITED jobs can be resumed; PENDING is already eligible
    for dequeue and shouldn't accept a resume that re-bumps priority.
    """
    app.state.store = store
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    resp = await client.post(f"/api/jobs/{job.job_id}/resume")
    assert resp.status_code == 409


async def test_resume_running_job_returns_409(client, app, store):
    app.state.store = store
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    resp = await client.post(f"/api/jobs/{job.job_id}/resume")
    assert resp.status_code == 409


async def test_resume_completed_job_returns_409(client, app, store):
    app.state.store = store
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.transition(job.job_id, JobStatus.COMPLETED,
                           completed_at=now_aware())
    resp = await client.post(f"/api/jobs/{job.job_id}/resume")
    assert resp.status_code == 409


async def test_resume_bypasses_retry_at_gate(client, app, store):
    """A RATE_LIMITED job whose `retry_at` is far in the future is normally
    NOT picked up by `dequeue_next`. After manual resume, the row's status
    is PENDING and retry_at is cleared, so dequeue would pick it on the next
    pass even before the natural retry_at would have allowed it.
    """
    app.state.store = store
    far_future = now_aware() + timedelta(days=7)
    job_id = await _make_rate_limited_job(store, retry_at=far_future)

    await client.post(f"/api/jobs/{job_id}/resume")

    # Confirm dequeue_next now picks it (even though retry_at was 7 days out).
    available = {PROVIDER}
    picked = await store.dequeue_next(available)
    assert picked is not None
    assert picked.job_id == job_id

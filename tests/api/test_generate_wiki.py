"""Tests for api.jobs.generate_wiki.

Bridges the new control plane to the legacy `run_wiki_generation` pipeline.
We don't exercise the real pipeline here (it's 500+ lines and will be moved
out from under WikiJob in a later slice). Instead we:
- Verify registration into JOB_HANDLERS.
- Verify the WikiJob → JobProgress translation.
- Verify handle_generate_wiki drives the pipeline via a stubbed
  run_wiki_generation and mirrors progress to the store.
- Verify pipeline failures surface as RuntimeError to the executor.
"""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore
from api.jobs import JOB_HANDLERS
import api.jobs.generate_wiki as gw_mod
from api.jobs.generate_wiki import (
    _purge_repo_artifacts,
    _wiki_job_to_progress,
    handle_generate_wiki,
)


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {
    "owner": "alice", "repo": "myrepo", "repo_type": "local",
    "language": "en", "local_path": "/tmp/x",
    "provider": PROVIDER,
}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def test_handler_registered_on_import():
    assert JOB_HANDLERS.get(JobType.GENERATE_WIKI) is handle_generate_wiki


# ---------------------------------------------------------------------------
# WikiJob → JobProgress translation
# ---------------------------------------------------------------------------

def test_wiki_job_to_progress_extracts_completed_pages():
    from api.wiki_generator import WikiJob, PageStatus

    wj = WikiJob(
        job_id="x", owner="a", repo="b", repo_type="local",
        created_at=time.time(), updated_at=time.time(),
        progress_pct=0.5,
        current_step="generating pages",
        pages_total=4, pages_completed=2,
        pages={
            "p1": PageStatus(page_id="p1", title="P1", status="completed"),
            "p2": PageStatus(page_id="p2", title="P2", status="completed"),
            "p3": PageStatus(page_id="p3", title="P3", status="generating"),
            "p4": PageStatus(page_id="p4", title="P4", status="pending"),
        },
    )
    p = _wiki_job_to_progress(wj)
    assert p.current_step == "generating pages"
    assert p.pages_total == 4
    assert p.pages_completed == 2
    assert set(p.pages_done) == {"p1", "p2"}
    assert p.steps_total == 8
    assert p.steps_done == 4   # 0.5 * 8


def test_wiki_job_to_progress_handles_empty():
    from api.wiki_generator import WikiJob

    wj = WikiJob(
        job_id="x", owner="a", repo="b", repo_type="local",
        created_at=time.time(), updated_at=time.time(),
    )
    p = _wiki_job_to_progress(wj)
    assert p.pages_total == 0
    assert p.pages_completed == 0
    assert p.pages_done == []


# ---------------------------------------------------------------------------
# handle_generate_wiki — happy path
# ---------------------------------------------------------------------------

async def test_handle_completes_when_pipeline_ok(store, monkeypatch):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    # Stub the legacy pipeline to mark the WikiJob completed and finish.
    from api import wiki_generator as wg

    async def fake_pipeline(legacy_id, request):
        wj = wg._jobs[legacy_id]
        wj.status = wg.JobStatus.COMPLETED
        wj.current_step = "done"
        wj.pages_total = 3
        wj.pages_completed = 3
        wj.progress_pct = 1.0

    monkeypatch.setattr(wg, "run_wiki_generation", fake_pipeline)

    fresh = await store.get_job(job.job_id)
    await handle_generate_wiki(fresh, store)

    refreshed = await store.get_job(job.job_id)
    # The executor (not handle) is responsible for the COMPLETED transition;
    # but the handler must have written a final progress snapshot.
    from api.job_model import JobProgress
    parsed = JobProgress.from_json(refreshed.progress)
    assert parsed.pages_total == 3
    assert parsed.pages_completed == 3
    assert parsed.current_step == "done"


async def test_handle_raises_on_pipeline_failure(store, monkeypatch):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    from api import wiki_generator as wg

    async def fake_pipeline(legacy_id, request):
        wj = wg._jobs[legacy_id]
        wj.status = wg.JobStatus.FAILED
        wj.error = "synthetic boom"

    monkeypatch.setattr(wg, "run_wiki_generation", fake_pipeline)

    fresh = await store.get_job(job.job_id)
    with pytest.raises(RuntimeError, match="synthetic boom"):
        await handle_generate_wiki(fresh, store)


async def test_handle_raises_cancellederror_on_pipeline_cancel(store, monkeypatch):
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    from api import wiki_generator as wg

    async def fake_pipeline(legacy_id, request):
        wj = wg._jobs[legacy_id]
        wj.status = wg.JobStatus.CANCELLED

    monkeypatch.setattr(wg, "run_wiki_generation", fake_pipeline)

    fresh = await store.get_job(job.job_id)
    with pytest.raises(asyncio.CancelledError):
        await handle_generate_wiki(fresh, store)


async def test_handle_propagates_rate_limit_from_pipeline(store, monkeypatch):
    """A RateLimitError raised inside the pipeline must propagate so the
    executor can transition to RATE_LIMITED."""
    from api.job_model import RateLimitError

    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    from api import wiki_generator as wg

    async def fake_pipeline(legacy_id, request):
        raise RateLimitError(retry_at=None, scope="provider",
                             provider=PROVIDER, message="overloaded")

    monkeypatch.setattr(wg, "run_wiki_generation", fake_pipeline)

    fresh = await store.get_job(job.job_id)
    with pytest.raises(RateLimitError):
        await handle_generate_wiki(fresh, store)


# ---------------------------------------------------------------------------
# _purge_repo_artifacts
# ---------------------------------------------------------------------------

def test_purge_repo_artifacts_deletes_and_recreates(tmp_path, monkeypatch):
    monkeypatch.setenv("PRELUDE_ROOT", str(tmp_path))
    import api.wiki_storage as ws
    monkeypatch.setattr(ws, "_PRELUDE_ROOT", None, raising=False)

    storage_dir = ws.get_storage_dir("alice", "myrepo", "local", "en", "main")
    os.makedirs(storage_dir)
    sentinel = os.path.join(storage_dir, "page.md")
    open(sentinel, "w").close()
    assert os.path.isfile(sentinel)

    _purge_repo_artifacts("local", "alice", "myrepo", "en", "main")

    assert os.path.isdir(storage_dir), "dir should be recreated"
    assert not os.path.isfile(sentinel), "old files should be gone"


def test_purge_repo_artifacts_idempotent_when_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("PRELUDE_ROOT", str(tmp_path))
    import api.wiki_storage as ws
    monkeypatch.setattr(ws, "_PRELUDE_ROOT", None, raising=False)

    # Directory does not exist — should not raise
    _purge_repo_artifacts("local", "alice", "norepo", "en", "main")

    storage_dir = ws.get_storage_dir("alice", "norepo", "local", "en", "main")
    assert os.path.isdir(storage_dir), "dir should be created even if it was missing"


# ---------------------------------------------------------------------------
# force_rebuild param
# ---------------------------------------------------------------------------

async def test_force_rebuild_in_params_does_not_purge_in_handler(store, monkeypatch, tmp_path):
    """Contract: purge is a one-shot operation done at the API endpoint
    BEFORE the job is created (api/api.py /api/wiki/generate + trigger);
    the handler must NEVER purge — otherwise a resume/retry of a
    force_rebuild job would re-wipe partial progress every attempt.
    Even if `force_rebuild` leaks into job params, handle_generate_wiki
    must not call _purge_repo_artifacts. (Replaces the obsolete
    handler-purges assertion; see generate_wiki.py:240 docstring.)"""
    monkeypatch.setenv("PRELUDE_ROOT", str(tmp_path))
    import api.wiki_storage as ws
    monkeypatch.setattr(ws, "_PRELUDE_ROOT", None, raising=False)

    params = {**PARAMS, "force_rebuild": True}
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=params,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    purge_calls: list[tuple] = []

    def fake_purge(repo_type, owner, repo, language):
        purge_calls.append((repo_type, owner, repo, language))

    monkeypatch.setattr(gw_mod, "_purge_repo_artifacts", fake_purge)

    from api import wiki_generator as wg

    async def fake_pipeline(legacy_id, request):
        wg._jobs[legacy_id].status = wg.JobStatus.COMPLETED

    monkeypatch.setattr(wg, "run_wiki_generation", fake_pipeline)

    fresh = await store.get_job(job.job_id)
    await handle_generate_wiki(fresh, store)

    assert purge_calls == [], (
        "handle_generate_wiki must not purge — purge is the endpoint's "
        "pre-job responsibility; handler purging re-wipes partial progress "
        "on every resume/retry"
    )


async def test_no_force_rebuild_skips_purge(store, monkeypatch):
    """Without force_rebuild, purge must not be called."""
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    purge_calls: list = []
    monkeypatch.setattr(gw_mod, "_purge_repo_artifacts", lambda *a: purge_calls.append(a))

    from api import wiki_generator as wg

    async def fake_pipeline(legacy_id, request):
        wg._jobs[legacy_id].status = wg.JobStatus.COMPLETED

    monkeypatch.setattr(wg, "run_wiki_generation", fake_pipeline)

    fresh = await store.get_job(job.job_id)
    await handle_generate_wiki(fresh, store)

    assert purge_calls == []

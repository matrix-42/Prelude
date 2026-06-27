"""QA tests for api.jobs.generate_wiki — the GENERATE_WIKI handler bridge.

The bridge wraps the legacy `run_wiki_generation` pipeline and mirrors its
WikiJob progress into the JobStore. There is no impl-side test file for
this slice; these tests cover the handler's boundary contracts directly,
mocking the legacy pipeline.

Contracts under test:
1. Successful run completes and final progress is flushed to the store.
2. Pipeline errors propagate up to the executor (NOT swallowed).
3. Pipeline-CANCELLED → handler raises CancelledError (executor → CANCELLED).
4. Mirror task is cancelled in `finally` even when the pipeline errors.
5. A crash inside the mirror loop must not kill the main run.
6. Handler does NOT catch CancelledError itself (CancelledError boundary
   contract from SCHEDULER.md §"Handler interface").
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore
from api.jobs.generate_wiki import handle_generate_wiki


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local",
          "language": "en", "local_path": "/tmp/x",
          "provider": PROVIDER, "tier": "large"}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


@pytest.fixture
def legacy_jobs(monkeypatch):
    """Replace api.wiki_generator._jobs with a fresh dict for each test."""
    fresh: dict[str, Any] = {}
    from api import wiki_generator
    monkeypatch.setattr(wiki_generator, "_jobs", fresh)
    # The handler reads _jobs by re-importing inside the function, so patching
    # the module attribute is sufficient.
    return fresh


def _fake_wiki_job(job_id: str, status: str = "completed",
                   pages_total: int = 4, pages_completed: int = 4,
                   current_step: str = "done", error: str | None = None) -> Any:
    """Build a mock WikiJob with the attributes the bridge reads."""
    from api.wiki_generator import JobStatus as LegacyStatus
    status_map = {
        "completed": LegacyStatus.COMPLETED,
        "failed": LegacyStatus.FAILED,
        "cancelled": LegacyStatus.CANCELLED,
        "running": LegacyStatus.GENERATING_PAGES,
    }
    return SimpleNamespace(
        job_id=job_id,
        status=status_map[status],
        progress_pct=1.0 if status == "completed" else 0.5,
        pages_total=pages_total,
        pages_completed=pages_completed,
        current_step=current_step,
        pages={f"p{i}": SimpleNamespace(status="completed", title=f"P{i}",
                                          content=f"# Page {i}")
               for i in range(pages_completed)},
        error=error,
        owner="alice", repo="myrepo", repo_type="local", language="en",
    )


async def _new_job(store, *, job_id_override: str | None = None):
    j = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    if job_id_override:
        # Tests don't currently need this branch, but kept for symmetry.
        return j
    await store.transition(j.job_id, JobStatus.RUNNING)
    return await store.get_job(j.job_id)


# ---------------------------------------------------------------------------
# 1. Happy path — pipeline completes, final progress flushed.
# ---------------------------------------------------------------------------

async def test_handler_success_flushes_final_progress(
    store, legacy_jobs, monkeypatch,
):
    """The handler must leave a populated `progress` snapshot in the DB
    when the legacy pipeline completes successfully — the legacy /wiki/status
    bridge depends on this.
    """
    job = await _new_job(store)

    async def fake_pipeline(legacy_job_id, request):
        # Simulate the pipeline writing a completed WikiJob into _jobs.
        legacy_jobs[legacy_job_id] = _fake_wiki_job(legacy_job_id)
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", fake_pipeline,
    )

    await handle_generate_wiki(job, store)

    refreshed = await store.get_job(job.job_id)
    progress = refreshed.progress_obj()
    assert progress.pages_total == 4
    assert progress.pages_completed == 4


# ---------------------------------------------------------------------------
# 2. Pipeline error propagates.
# ---------------------------------------------------------------------------

async def test_handler_propagates_pipeline_runtime_error(
    store, legacy_jobs, monkeypatch,
):
    """A RuntimeError from the pipeline must reach the executor, not be
    swallowed by the bridge. SCHEDULER.md §"Handler interface" rule 2.
    """
    from api.wiki_generator import JobStatus as LegacyStatus
    job = await _new_job(store)

    async def fake_pipeline(legacy_job_id, request):
        # Mutate the existing WikiJob in place — the bridge holds a local
        # reference, so a dict-replacement won't be visible to its check.
        wj = legacy_jobs[legacy_job_id]
        wj.status = LegacyStatus.FAILED
        wj.error = "boom"
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", fake_pipeline,
    )

    with pytest.raises(RuntimeError, match="boom"):
        await handle_generate_wiki(job, store)


# ---------------------------------------------------------------------------
# 3. Pipeline-CANCELLED → CancelledError.
# ---------------------------------------------------------------------------

async def test_handler_raises_cancelled_when_pipeline_cancels(
    store, legacy_jobs, monkeypatch,
):
    """A legacy CANCELLED status must surface as CancelledError so the
    executor's `except asyncio.CancelledError` path runs.
    """
    from api.wiki_generator import JobStatus as LegacyStatus
    job = await _new_job(store)

    async def fake_pipeline(legacy_job_id, request):
        wj = legacy_jobs[legacy_job_id]
        wj.status = LegacyStatus.CANCELLED
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", fake_pipeline,
    )

    with pytest.raises(asyncio.CancelledError):
        await handle_generate_wiki(job, store)


# ---------------------------------------------------------------------------
# 4. Mirror task is cancelled even when pipeline errors.
# ---------------------------------------------------------------------------

async def test_mirror_task_is_cancelled_on_pipeline_error(
    store, legacy_jobs, monkeypatch,
):
    """If the pipeline raises, the bridge's `finally` must cancel the
    mirror task. Otherwise it leaks for the lifetime of the process.
    """
    job = await _new_job(store)
    mirror_was_cancelled = {"flag": False}

    # Replace the mirror loop with a sentinel that records cancellation.
    real_mirror = None
    async def sentinel_mirror(*_a, **_kw):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            mirror_was_cancelled["flag"] = True
            raise

    import api.jobs.generate_wiki as gw
    monkeypatch.setattr(gw, "_mirror_progress_loop", sentinel_mirror)

    from api.wiki_generator import JobStatus as LegacyStatus

    async def fake_pipeline(legacy_job_id, request):
        # Yield once so the mirror task gets to start before we fail.
        # Without this, mirror.cancel() fires before the task ever entered
        # its body, and asyncio short-circuits without running our sentinel.
        await asyncio.sleep(0)
        wj = legacy_jobs[legacy_job_id]
        wj.status = LegacyStatus.FAILED
        wj.error = "kaboom"
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", fake_pipeline,
    )

    with pytest.raises(RuntimeError):
        await handle_generate_wiki(job, store)

    assert mirror_was_cancelled["flag"], (
        "Mirror task was not cancelled when the pipeline raised"
    )


# ---------------------------------------------------------------------------
# 5. Mirror loop crash does not kill the run.
# ---------------------------------------------------------------------------

async def test_mirror_loop_crash_does_not_kill_handler(
    store, legacy_jobs, monkeypatch,
):
    """If the mirror loop raises mid-flight (e.g. a transient store error),
    the main pipeline must still complete. The handler awaits the mirror
    only inside `try: await mirror except (CancelledError, Exception): pass`.
    """
    job = await _new_job(store)

    import api.jobs.generate_wiki as gw

    async def crashing_mirror(*_a, **_kw):
        await asyncio.sleep(0.01)
        raise RuntimeError("mirror simulated crash")
    monkeypatch.setattr(gw, "_mirror_progress_loop", crashing_mirror)

    async def fake_pipeline(legacy_job_id, request):
        # Pipeline takes longer than the mirror's crash so we can verify
        # the main run survives the mirror's failure.
        await asyncio.sleep(0.05)
        legacy_jobs[legacy_job_id] = _fake_wiki_job(legacy_job_id)
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", fake_pipeline,
    )

    # Must NOT raise.
    await handle_generate_wiki(job, store)
    refreshed = await store.get_job(job.job_id)
    assert refreshed.progress_obj().pages_total == 4


# ---------------------------------------------------------------------------
# 6. Handler does NOT catch CancelledError itself.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# G6 — Long-running mirror with rapid progress emits.
# Steady-state correctness: each progress write lands; mirror exits cleanly
# on completion; no asyncio task leak (poll for `mirror:` task absence).
# ---------------------------------------------------------------------------

async def test_long_running_mirror_handles_rapid_progress_emits(
    store, legacy_jobs, monkeypatch,
):
    """Handler runs ~0.5s with 10 rapid WikiJob mutations; mirror's 1s poll
    interval is shortened so several mirror ticks happen during the run.
    Verify final progress reflects the last WikiJob state and the mirror
    task is gone after handler returns (no leak).
    """
    import asyncio
    import api.jobs.generate_wiki as gw
    from api.wiki_generator import JobStatus as LegacyStatus

    # Speed up the mirror so we observe multiple ticks per test.
    monkeypatch.setattr(gw, "PROGRESS_POLL_INTERVAL_S", 0.05)

    job = await _new_job(store)

    async def fake_pipeline(legacy_job_id, request):
        wj = legacy_jobs[legacy_job_id]
        # Drive 10 rapid progress mutations; mirror should pick most up.
        for i in range(10):
            wj.pages_total = 10
            wj.pages_completed = i + 1
            wj.current_step = f"page {i + 1}/10"
            wj.progress_pct = (i + 1) / 10
            wj.pages = {f"p{j}": SimpleNamespace(status="completed",
                                                  title=f"P{j}",
                                                  content=f"# P{j}")
                        for j in range(i + 1)}
            await asyncio.sleep(0.06)  # > poll interval
        wj.status = LegacyStatus.COMPLETED
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", fake_pipeline,
    )

    # Snapshot tasks before.
    tasks_before = {t.get_name() for t in asyncio.all_tasks()}

    await handle_generate_wiki(job, store)

    # Final progress: last write reflects pages_completed=10.
    refreshed = await store.get_job(job.job_id)
    progress = refreshed.progress_obj()
    assert progress.pages_completed == 10
    assert progress.pages_total == 10

    # Give the event loop one tick to clean up done tasks.
    await asyncio.sleep(0)

    # Mirror task must not still be running.
    mirror_tasks = [
        t for t in asyncio.all_tasks()
        if t.get_name().startswith("mirror:")
        and not t.done()
    ]
    assert mirror_tasks == [], (
        f"mirror task leaked after handler returned: {mirror_tasks}"
    )


async def test_handler_does_not_swallow_cancelled_error(
    store, legacy_jobs, monkeypatch,
):
    """SCHEDULER.md §"Handler interface" rule 2: handlers must not catch
    CancelledError. If task.cancel() is fired while the handler is awaiting
    the pipeline, CancelledError must propagate up.
    """
    job = await _new_job(store)

    async def long_pipeline(legacy_job_id, request):
        legacy_jobs[legacy_job_id] = _fake_wiki_job(
            legacy_job_id, status="running", pages_completed=0,
        )
        await asyncio.sleep(60)  # too long; will be cancelled
    monkeypatch.setattr(
        "api.wiki_generator.run_wiki_generation", long_pipeline,
    )

    task = asyncio.create_task(handle_generate_wiki(job, store))
    await asyncio.sleep(0.05)  # let the pipeline start
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

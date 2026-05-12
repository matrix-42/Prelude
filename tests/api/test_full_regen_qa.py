"""FULL_REGEN handler — slice 15 (Phase C).

IMPL slice 15 (`0164b7b`) shipped `api/jobs/full_regen.py` with no
backend tests (their commit message: "Total Python suite: 367 passing"
— same baseline before the slice). Filling that gap.

Contract under test (from the handler docstring + SCHEDULER_UI.md §C):
- Purge wipes the storage directory and recreates it empty.
- Purge is idempotent — missing directory is not an error.
- resume_context is seeded BEFORE the purge so an early
  RateLimitError can still transition (the resume_context contract
  in SCHEDULER.md).
- resume_context flips to "regenerating" after purge succeeds.
- Handler delegates to `_generate_single_repo` (which finds an empty
  disk and runs from zero — no resume short-circuit).
- JobType.FULL_REGEN is registered and is in LLM_JOB_TYPES (must
  hold the per-provider lock).
"""
from __future__ import annotations

import os

import pytest

from api import wiki_storage
from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    PreludeJob,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore
from api.jobs import JOB_HANDLERS, LLM_JOB_TYPES
import api.jobs.full_regen as fr_mod
from api.jobs.full_regen import (
    _purge_repo_artifacts,
    handle_full_regen,
)


pytestmark = pytest.mark.api


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"
PROVIDER = "claude-code-subscription"


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


def _seed_storage(*, with_pages: bool = True) -> str:
    """Materialise a wiki storage dir with a manifest + a page file."""
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    if with_pages:
        wiki_storage.save_manifest(
            OWNER, REPO, REPO_TYPE, LANG,
            wiki_structure={
                "id": REPO, "title": REPO,
                "pages": [{"id": "p1", "title": "P1", "filePaths": [],
                           "importance": "low", "relatedPages": []}],
            },
            repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        )
        wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, "p1", "# P1\n")
    return storage_dir


async def _new_job(store, **param_overrides) -> PreludeJob:
    params = {
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "local_path": "/tmp/x",
        "provider": PROVIDER,
    }
    params.update(param_overrides)
    job = await store.create_job(
        job_type=JobType.FULL_REGEN,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER, params=params,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    return await store.get_job(job.job_id)


# ---------------------------------------------------------------------------
# Registration / wiring.
# ---------------------------------------------------------------------------

def test_full_regen_handler_is_registered():
    """FULL_REGEN must be in JOB_HANDLERS or the executor will route it
    to RuntimeError("no handler registered…").
    """
    assert JobType.FULL_REGEN in JOB_HANDLERS
    assert JOB_HANDLERS[JobType.FULL_REGEN] is handle_full_regen


def test_full_regen_is_in_llm_job_types():
    """FULL_REGEN delegates to `_generate_single_repo` which calls the
    LLM — it MUST be in LLM_JOB_TYPES so the executor holds the
    per-provider lock for its full duration. A missing entry would
    let two LLM jobs burn the same provider quota concurrently.
    """
    assert JobType.FULL_REGEN in LLM_JOB_TYPES


# ---------------------------------------------------------------------------
# _purge_repo_artifacts: behavior.
# ---------------------------------------------------------------------------

def test_purge_removes_existing_artifacts():
    """Purge wipes the storage directory contents."""
    storage_dir = _seed_storage(with_pages=True)
    assert os.path.isfile(
        os.path.join(storage_dir, "manifest.json")
    )
    assert os.path.isfile(
        os.path.join(storage_dir, "pages", "p1.md")
    )

    _purge_repo_artifacts(REPO_TYPE, OWNER, REPO, LANG)

    # Directory still exists (recreated empty), but contents are gone.
    assert os.path.isdir(storage_dir)
    assert not os.path.exists(os.path.join(storage_dir, "manifest.json"))
    assert not os.path.exists(os.path.join(storage_dir, "pages", "p1.md"))


def test_purge_recreates_empty_dir_so_writes_succeed():
    """After purge the dir must exist as an empty directory — subsequent
    `_generate_single_repo` writes need a writable target.
    """
    _seed_storage(with_pages=True)
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)

    _purge_repo_artifacts(REPO_TYPE, OWNER, REPO, LANG)

    assert os.path.isdir(storage_dir)
    assert os.listdir(storage_dir) == []


def test_purge_idempotent_on_missing_directory():
    """A first-time FULL_REGEN on a never-generated repo must not raise.
    Idempotency is necessary because slice 15's resume contract may
    re-purge after a rate-limit hit.
    """
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    assert not os.path.exists(storage_dir)

    # Must not raise.
    _purge_repo_artifacts(REPO_TYPE, OWNER, REPO, LANG)

    assert os.path.isdir(storage_dir)


def test_purge_idempotent_when_called_twice():
    """Re-purge after the dir was recreated empty must not raise either."""
    _seed_storage(with_pages=True)
    _purge_repo_artifacts(REPO_TYPE, OWNER, REPO, LANG)
    # Second purge — directory is already empty.
    _purge_repo_artifacts(REPO_TYPE, OWNER, REPO, LANG)


# ---------------------------------------------------------------------------
# Handler: resume_context contract.
# ---------------------------------------------------------------------------

async def test_handler_seeds_resume_context_before_purge(store, monkeypatch):
    """resume_context must be set BEFORE the purge runs. If a
    RateLimitError fires during purge (e.g. shutil hits a permission
    issue mid-walk), the executor's `transition(RATE_LIMITED)` requires
    a non-empty resume_context — without the seed it would raise
    ValueError and route to FAILED.
    """
    job = await _new_job(store)

    seen_contexts: list[dict] = []

    real_update = store.update_resume_context

    async def capturing_update(job_id, ctx):
        seen_contexts.append(dict(ctx))
        return await real_update(job_id, ctx)
    monkeypatch.setattr(store, "update_resume_context", capturing_update)

    # Stub _generate_single_repo so we don't hit the LLM path.
    async def fake_single_repo(*, params, progress_cb=None):
        return None
    monkeypatch.setattr(fr_mod, "_generate_single_repo", fake_single_repo)

    _seed_storage(with_pages=True)
    await handle_full_regen(job, store)

    # First context emitted is the pre-purge seed.
    assert len(seen_contexts) >= 2
    first = seen_contexts[0]
    assert first.get("phase") == "purging"
    assert first.get("purge_complete") is False


async def test_handler_updates_resume_context_after_purge(store, monkeypatch):
    """After purge succeeds, resume_context flips to phase=regenerating
    + purge_complete=true. This lets the resume path know whether to
    re-purge (if it crashed during purge) or skip straight to regen.
    """
    job = await _new_job(store)

    seen_contexts: list[dict] = []
    real_update = store.update_resume_context

    async def capturing(job_id, ctx):
        seen_contexts.append(dict(ctx))
        return await real_update(job_id, ctx)
    monkeypatch.setattr(store, "update_resume_context", capturing)

    async def fake_single_repo(*, params, progress_cb=None):
        return None
    monkeypatch.setattr(fr_mod, "_generate_single_repo", fake_single_repo)

    _seed_storage(with_pages=True)
    await handle_full_regen(job, store)

    # The post-purge update is the second context.
    assert any(
        ctx.get("phase") == "regenerating" and ctx.get("purge_complete") is True
        for ctx in seen_contexts
    ), f"never observed phase=regenerating in resume_context updates: {seen_contexts}"


# ---------------------------------------------------------------------------
# Handler delegates to _generate_single_repo with the same params.
# ---------------------------------------------------------------------------

async def test_handler_calls_generate_single_repo_after_purge(store, monkeypatch):
    """After the purge step, the handler must delegate to
    _generate_single_repo. A regression that drops the call would leave
    the wiki dir empty — the user clicks Regenerate and sees nothing.
    """
    job = await _new_job(store, model="sonnet")

    captured: dict = {}

    async def fake_single_repo(*, params, progress_cb=None):
        captured["params"] = dict(params)

    monkeypatch.setattr(fr_mod, "_generate_single_repo", fake_single_repo)

    _seed_storage(with_pages=True)
    await handle_full_regen(job, store)

    assert "params" in captured, (
        "handler did not call _generate_single_repo after purge"
    )
    # Params flow through verbatim (model/owner/repo all preserved).
    assert captured["params"]["owner"] == OWNER
    assert captured["params"]["repo"] == REPO
    assert captured["params"]["model"] == "sonnet"


async def test_handler_purges_then_calls_generate(store, monkeypatch):
    """End-to-end ordering: by the time _generate_single_repo runs,
    the wiki directory must already be empty. Defends the contract
    "regen sees fresh disk".
    """
    job = await _new_job(store)

    storage_dir = _seed_storage(with_pages=True)
    contents_at_generate_time: list[str] = []

    async def fake_single_repo(*, params, progress_cb=None):
        if os.path.isdir(storage_dir):
            contents_at_generate_time.extend(os.listdir(storage_dir))

    monkeypatch.setattr(fr_mod, "_generate_single_repo", fake_single_repo)

    await handle_full_regen(job, store)

    assert contents_at_generate_time == [], (
        f"_generate_single_repo ran with non-empty disk: "
        f"{contents_at_generate_time}"
    )

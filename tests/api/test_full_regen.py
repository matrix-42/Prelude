"""IMPL-side smoke tests for FULL_REGEN handler.

Owns the contract from the impl side: purge happens, regen path is
called with empty disk. QA's `test_full_regen_qa.py` (slice 5a353f1)
covers boundary cases — this file is here so a future regression in
purging would surface in the same commit that caused it.
"""
from __future__ import annotations

import json
import os

import pytest

from api import wiki_storage
from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore
from api.jobs import JOB_HANDLERS
import api.jobs.full_regen  # noqa: F401  side-effect: register handler
from api.jobs.full_regen import _purge_repo_artifacts, handle_full_regen


pytestmark = pytest.mark.api


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"
PROVIDER = "claude-code-subscription"


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Handler registration
# ---------------------------------------------------------------------------

def test_full_regen_handler_is_registered():
    assert JOB_HANDLERS.get(JobType.FULL_REGEN) is handle_full_regen


# ---------------------------------------------------------------------------
# Purge primitive
# ---------------------------------------------------------------------------

def test_purge_repo_artifacts_removes_pages_and_manifest():
    """After purge, every wiki artifact under the storage dir must be gone.
    The dir itself is recreated empty so subsequent writes succeed."""
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_manifest(
        OWNER, REPO, REPO_TYPE, LANG,
        wiki_structure={"pages": [{"id": "p1", "filePaths": ["s.py"]}]},
        repo_info={"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        git={"commit": "abc"},
    )
    wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, "p1", "# P1\nbody\n")
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    assert os.path.isfile(os.path.join(storage_dir, "manifest.json"))
    assert os.path.isfile(os.path.join(storage_dir, "pages", "p1.md"))

    _purge_repo_artifacts(REPO_TYPE, OWNER, REPO, LANG)

    # Dir exists but empty.
    assert os.path.isdir(storage_dir)
    assert os.listdir(storage_dir) == []


def test_purge_repo_artifacts_idempotent_on_missing_dir():
    """Calling purge on a never-generated repo is a no-op, not an error."""
    _purge_repo_artifacts(REPO_TYPE, "never", "exists", LANG)


def test_purge_repo_artifacts_does_not_touch_other_repos():
    wiki_storage.ensure_storage_dir(OWNER, "to_purge", REPO_TYPE, LANG)
    wiki_storage.save_page(OWNER, "to_purge", REPO_TYPE, LANG, "x", "# X\nbody\n")
    wiki_storage.ensure_storage_dir(OWNER, "to_keep", REPO_TYPE, LANG)
    wiki_storage.save_page(OWNER, "to_keep", REPO_TYPE, LANG, "y", "# Y\nbody\n")

    _purge_repo_artifacts(REPO_TYPE, OWNER, "to_purge", LANG)

    # Only the targeted repo was purged.
    keep_path = os.path.join(
        wiki_storage.get_storage_dir(OWNER, "to_keep", REPO_TYPE, LANG),
        "pages", "y.md",
    )
    assert os.path.isfile(keep_path)
    purge_pages = os.path.join(
        wiki_storage.get_storage_dir(OWNER, "to_purge", REPO_TYPE, LANG),
        "pages",
    )
    assert not os.path.isdir(purge_pages)


# ---------------------------------------------------------------------------
# Handler — purge happens before regen
# ---------------------------------------------------------------------------

async def test_handler_purges_before_calling_generate(monkeypatch, store):
    """The handler must purge BEFORE delegating to _generate_single_repo,
    so the resume path sees an empty directory and rebuilds from zero."""
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
    wiki_storage.save_page(OWNER, REPO, REPO_TYPE, LANG, "old", "# Old\n")

    # Spy on _generate_single_repo: when it's called, the page file
    # `old.md` MUST already be gone.
    called_with: dict = {}

    async def fake_generate(*, params, progress_cb=None):
        storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        old_md = os.path.join(storage_dir, "pages", "old.md")
        called_with["old_existed_when_generate_called"] = os.path.isfile(old_md)

    import api.jobs.full_regen as fr_mod
    monkeypatch.setattr(fr_mod, "_generate_single_repo", fake_generate)

    job = await store.create_job(
        job_type=JobType.FULL_REGEN,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL,
        priority=Priority.HIGH,
        provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "provider": PROVIDER},
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    fresh = await store.get_job(job.job_id)
    await handle_full_regen(fresh, store)

    assert called_with["old_existed_when_generate_called"] is False, (
        "Purge did not run before _generate_single_repo — the resume path "
        "would have skipped the existing page"
    )


async def test_handler_seeds_resume_context_before_purge(monkeypatch, store):
    """A RateLimitError raised mid-purge (or mid-generate) needs a non-empty
    resume_context to satisfy transition()'s contract. The handler seeds
    it as the very first action."""
    job = await store.create_job(
        job_type=JobType.FULL_REGEN,
        repo_key=make_repo_key(REPO_TYPE, OWNER, REPO, LANG),
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider=PROVIDER,
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "provider": PROVIDER},
    )
    await store.transition(job.job_id, JobStatus.RUNNING)

    # Stub the generate call to no-op.
    import api.jobs.full_regen as fr_mod

    async def noop(*, params, progress_cb=None):
        pass
    monkeypatch.setattr(fr_mod, "_generate_single_repo", noop)

    fresh = await store.get_job(job.job_id)
    await handle_full_regen(fresh, store)

    refreshed = await store.get_job(job.job_id)
    ctx = json.loads(refreshed.resume_context or "{}")
    assert ctx.get("phase") in ("regenerating", "purging")
    # purge_complete should be True after the handler returned successfully.
    assert ctx.get("purge_complete") is True

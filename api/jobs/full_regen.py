"""FULL_REGEN handler.

Wipes the entire wiki output directory for a repo and regenerates
from scratch. Per docs/SCHEDULER_UI.md §Phase C: this is the
*real* "regenerate" path — no resume, no per-round cache reuse,
no skip-because-already-done. The handler deletes everything and
re-runs `_generate_single_repo`, which treats the empty directory
as a fresh start.

Trigger surface: `POST /api/jobs/trigger/FULL_REGEN`. The repo
page's "Regenerate Context" button (slice 15 frontend) wires to
this with a confirmation modal.
"""
from __future__ import annotations

import logging
import os
import shutil

from api import wiki_storage
from api.job_model import JobType, PreludeJob, parse_repo_key
from api.jobs import register
from api.jobs.generate_wiki import _generate_single_repo


logger = logging.getLogger(__name__)


def _purge_repo_artifacts(
    repo_type: str, owner: str, repo: str, language: str,
) -> None:
    """Delete the wiki output directory for a repo. Idempotent —
    a missing directory is not an error.

    Removes everything under
    `~/.prelude/wikis/<repo_type>__<owner>__<repo>__<language>/`
    so the resume path finds nothing on disk and runs from zero.
    """
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language)
    if os.path.isdir(storage_dir):
        shutil.rmtree(storage_dir, ignore_errors=False)
        logger.info(f"FULL_REGEN: purged {storage_dir}")
    # Recreate the directory so subsequent writes succeed.
    os.makedirs(storage_dir, exist_ok=True)


async def handle_full_regen(job: PreludeJob, store) -> None:
    params = job.params_dict()
    repo_type, owner, repo, language = parse_repo_key(job.repo_key)

    # Seed resume_context immediately so an early RateLimitError
    # still has something to persist (transition contract).
    await store.update_resume_context(job.job_id, {
        "phase": "purging",
        "purge_complete": False,
    })

    _purge_repo_artifacts(repo_type, owner, repo, language)

    await store.update_resume_context(job.job_id, {
        "phase": "regenerating",
        "purge_complete": True,
    })

    # Delegate to the existing single-repo generation path. Disk is
    # now empty so it starts from zero.
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language)
    await _generate_single_repo(params=params, progress_cb=None)
    # Note: re-purge on resume is intentionally idempotent. If a
    # rate-limit hits during regeneration AFTER purge, the resume
    # picks up via the legacy disk-scan (which finds nothing post-
    # purge → starts from zero). The purge step itself is fast and
    # safe to repeat; it always leaves the dir empty before the
    # regeneration phase.
    _ = storage_dir   # silence unused-var lints in stricter setups


# Side-effect: register on import.
register(JobType.FULL_REGEN, handle_full_regen)

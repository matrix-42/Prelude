"""Disk-authoritative status bridge — TEST_COVERAGE.md §4.4.

SCHEDULER.md "Authority" boundary contract: disk artifacts are authoritative
for *completion*; SQLite is authoritative for *lifecycle*. The status
endpoint must derive `completed_pages` from disk (manifest + page files),
NOT from `progress.pages_done`.

These tests assert exactly that: an empty `progress.pages_done` plus N
page files on disk → `pages_completed = N` in the response.

Unblocked by slice 8 (api.py rewire). Stub LLM not needed since we
never trigger generation — we hit the read endpoint directly.
"""
from __future__ import annotations

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
)
from api.job_store import JobStore


pytestmark = pytest.mark.api


OWNER, REPO, REPO_TYPE, LANG = "alice", "myrepo", "local", "en"
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
PROVIDER = "claude-code-subscription"
PARAMS = {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
          "language": LANG, "branch": "main",
          "local_path": "/tmp/x", "provider": PROVIDER}
MOD = REPO  # Synthetic-root module name == repo name


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


def _seed_manifest(pages_meta: list[dict]) -> None:
    """Write generation.yaml + modules/{MOD}/manifest.json for multi-module layout."""
    import json as _json
    import os
    from api import wiki_storage
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    os.makedirs(storage_dir, exist_ok=True)
    wiki_storage.update_generation_yaml_safe(
        storage_dir,
        updates={"init": {"owner": OWNER, "repo": REPO,
                          "repo_type": REPO_TYPE, "language": LANG,
                          "branch": "main"}},
    )
    mod_dir = os.path.join(storage_dir, "modules", MOD)
    os.makedirs(os.path.join(mod_dir, "pages"), exist_ok=True)
    with open(os.path.join(mod_dir, "manifest.json"), "w", encoding="utf-8") as _f:
        _json.dump({
            "wiki_structure": {"id": MOD, "title": REPO, "pages": pages_meta},
        }, _f)


def _seed_page_file(page_id: str, content: str) -> None:
    """Write a page file into the module pages directory."""
    import os
    from api import wiki_storage
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    pages_dir = os.path.join(storage_dir, "modules", MOD, "pages")
    os.makedirs(pages_dir, exist_ok=True)
    with open(os.path.join(pages_dir, f"{page_id}.md"), "w", encoding="utf-8") as _f:
        _f.write(content)


async def _new_running_job_with_empty_progress(store) -> str:
    """Create a job whose `progress.pages_done` is empty — simulates
    the post-restart bridge state where the store hasn't seen any
    progress mirror writes yet, but disk artifacts already exist."""
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER, params=PARAMS,
    )
    await store.transition(job.job_id, JobStatus.RUNNING)
    return job.job_id


# ---------------------------------------------------------------------------
# 1. Disk pages reported when progress.pages_done is empty (post-restart).
# ---------------------------------------------------------------------------

async def test_status_returns_disk_pages_when_progress_empty(
    client, app, store,
):
    # Force the status endpoint to use our test store.
    app.state.store = store

    job_id = await _new_running_job_with_empty_progress(store)
    _seed_manifest([
        {"id": "intro", "title": "Intro", "importance": "high",
         "filePaths": ["README.md"], "relatedPages": ["arch"]},
        {"id": "arch", "title": "Architecture", "importance": "high",
         "filePaths": ["ARCHITECTURE.md"], "relatedPages": []},
        {"id": "api", "title": "API", "importance": "medium",
         "filePaths": [], "relatedPages": []},
    ])
    # Save 2 of 3 pages to disk.
    _seed_page_file("intro", "# Intro\n\nWelcome.")
    _seed_page_file("arch", "# Architecture\n\nDesign.")

    resp = await client.get(f"/api/wiki/status/{job_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # Disk authority: 2 pages on disk → pages_completed = 2 even though
    # progress.pages_done is empty.
    assert body["pages_total"] == 3
    assert body["pages_completed"] == 2

    completed = body["completed_pages"]
    assert set(completed.keys()) == {f"{MOD}__intro", f"{MOD}__arch"}
    assert completed[f"{MOD}__intro"]["content"] == "# Intro\n\nWelcome."
    assert completed[f"{MOD}__intro"]["title"] == "Intro"
    assert completed[f"{MOD}__intro"]["filePaths"] == ["README.md"]
    assert completed[f"{MOD}__intro"]["importance"] == "high"
    assert completed[f"{MOD}__intro"]["relatedPages"] == ["arch"]


# ---------------------------------------------------------------------------
# 2. Disk file with no manifest entry is NOT reported.
# ---------------------------------------------------------------------------

async def test_status_omits_disk_pages_not_in_manifest(client, app, store):
    """The manifest is the catalogue. A stray .md on disk that isn't
    listed in `wiki_structure.pages` must not appear in `completed_pages`.
    """
    app.state.store = store
    job_id = await _new_running_job_with_empty_progress(store)
    _seed_manifest([
        {"id": "intro", "title": "Intro", "importance": "low",
         "filePaths": [], "relatedPages": []},
    ])
    _seed_page_file("intro", "# Intro")
    _seed_page_file("orphan", "# Orphan that is not in the manifest")

    resp = await client.get(f"/api/wiki/status/{job_id}")
    body = resp.json()

    assert body["pages_completed"] == 1
    assert set(body["completed_pages"].keys()) == {f"{MOD}__intro"}


# ---------------------------------------------------------------------------
# 3. Manifest entry without a corresponding file is NOT reported.
# ---------------------------------------------------------------------------

async def test_status_omits_manifest_pages_with_missing_files(
    client, app, store,
):
    """SCHEDULER.md "Authority": a page is "complete" only when the file
    is present. Listed-but-missing pages don't count.
    """
    app.state.store = store
    job_id = await _new_running_job_with_empty_progress(store)
    _seed_manifest([
        {"id": "intro", "title": "Intro", "importance": "low",
         "filePaths": [], "relatedPages": []},
        {"id": "missing", "title": "Missing", "importance": "low",
         "filePaths": [], "relatedPages": []},
    ])
    _seed_page_file("intro", "# Intro")
    # `missing.md` is intentionally not written.

    resp = await client.get(f"/api/wiki/status/{job_id}")
    body = resp.json()

    assert body["pages_total"] == 2
    assert body["pages_completed"] == 1
    assert f"{MOD}__missing" not in body["completed_pages"]


# ---------------------------------------------------------------------------
# 4. Empty-content file is treated as not-complete.
# ---------------------------------------------------------------------------

async def test_status_omits_empty_page_files(client, app, store):
    """`wiki_storage.read_page` returns falsy for empty files; the bridge
    skips falsy content (`if not content: continue`).
    """
    app.state.store = store
    job_id = await _new_running_job_with_empty_progress(store)
    _seed_manifest([
        {"id": "real", "title": "R", "importance": "low",
         "filePaths": [], "relatedPages": []},
        {"id": "empty", "title": "E", "importance": "low",
         "filePaths": [], "relatedPages": []},
    ])
    _seed_page_file("real", "# Real")
    _seed_page_file("empty", "")  # empty content

    resp = await client.get(f"/api/wiki/status/{job_id}")
    body = resp.json()
    assert body["pages_completed"] == 1
    assert f"{MOD}__empty" not in body["completed_pages"]


# ---------------------------------------------------------------------------
# 5. Unknown job → 404.
# ---------------------------------------------------------------------------

async def test_status_unknown_job_returns_404(client, app, store):
    app.state.store = store
    resp = await client.get("/api/wiki/status/does-not-exist")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 6. progress.current_step is preserved separately from disk-derived counts.
# ---------------------------------------------------------------------------

async def test_status_preserves_current_step_from_progress(
    client, app, store,
):
    """`progress` remains the source for `current_step` and `progress_pct`
    (the UI's progress bar), even though `pages_completed` comes from disk.
    """
    from api.job_model import JobProgress

    app.state.store = store
    job_id = await _new_running_job_with_empty_progress(store)
    await store.update_progress(
        job_id,
        JobProgress(
            steps_total=8, steps_done=3,
            current_step="generating pages",
            pages_total=3, pages_completed=1, pages_done=["a"],
        ),
    )
    _seed_manifest([
        {"id": "a", "title": "A", "importance": "low",
         "filePaths": [], "relatedPages": []},
    ])
    _seed_page_file("a", "# A")

    resp = await client.get(f"/api/wiki/status/{job_id}")
    body = resp.json()
    # current_step from progress, NOT from disk.
    assert body["current_step"] == "generating pages"
    # progress_pct = 3/8.
    assert abs(body["progress_pct"] - 3 / 8) < 1e-6
    # pages_completed from DISK (= 1 page file on disk), not from progress.
    assert body["pages_completed"] == 1

"""[NOW] /api/processed_projects — TEST_COVERAGE.md §3.7.

Lists registered/cached wiki projects.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_processed_projects_empty_when_no_cache(client):
    """Fresh tmp wiki root → empty list."""
    resp = await client.get("/api/processed_projects")
    assert resp.status_code == 200
    body = resp.json()
    assert body == []


async def test_processed_projects_lists_seeded_wikis(client):
    """A wiki saved via wiki_storage shows up in the listing.

    Phase 4 E: wikis are branch-aware. Seed under the 5-part storage
    dir for `branch=main` so the listing picks it up — `list_all_wikis`
    no longer surfaces branchless / 4-part orphans.
    """
    from api import wiki_storage
    wiki_storage.update_generation_yaml_safe(
        wiki_storage.get_storage_dir("alice", "myrepo", "local", "en", "main"),
        updates={"init": {"owner": "alice", "repo": "myrepo",
                          "repo_type": "local", "language": "en",
                          "branch": "main"}},
    )

    resp = await client.get("/api/processed_projects")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) >= 1
    entry = next((e for e in body if e["repo"] == "myrepo"), None)
    assert entry is not None, f"myrepo not in {body}"
    assert entry["owner"] == "alice"
    assert entry["repo_type"] == "local"
    assert entry["language"] == "en"
    assert entry["branch"] == "main"


async def test_processed_projects_token_badge_fields(client, app, monkeypatch):
    """Token-expiry design (danger zone D9): entries with a stored token get
    token_state/token_days_left; entries without one carry None and the
    payload stays otherwise identical."""
    from datetime import datetime, timedelta, timezone
    from cryptography.fernet import Fernet
    from api import wiki_storage
    from api.job_model import make_repo_key
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())

    for repo in ("tokrepo", "plainrepo"):
        wiki_storage.update_generation_yaml_safe(
            wiki_storage.get_storage_dir("alice", repo, "local", "en", "main"),
            updates={"init": {"owner": "alice", "repo": repo,
                              "repo_type": "local", "language": "en",
                              "branch": "main"},
                     # Real remote captured at generation time — the entry
                     # must pass it through (provider-diff review B5: without
                     # it the FE synthesizes a github.com URL, the wrong host
                     # for self-hosted wikis).
                     "git": {"branch": "main", "commit_short": "abc1234",
                             "remote_url":
                                 f"https://git.corp/acme/{repo}.git"}},
        )

    key = make_repo_key("local", "alice", "tokrepo", "en", "main")
    r = await client.put("/api/secrets/token",
                         json={"repo_key": key, "token": "tok-for-badge-test"})
    assert r.status_code == 200
    store = app.state.store
    # UTC, matching _token_state's day math (a local date would skew by one
    # day across the UTC midnight boundary).
    utc_today = datetime.now(timezone.utc).date()
    await store.set_secret_probe_meta(
        key, "token",
        expires_at=(utc_today + timedelta(days=3)).isoformat(),
        verified_at="2026-01-01T00:00:00+00:00", probe_error=None)

    resp = await client.get("/api/processed_projects")
    assert resp.status_code == 200
    body = resp.json()
    tok = next(e for e in body if e["repo"] == "tokrepo")
    plain = next(e for e in body if e["repo"] == "plainrepo")
    assert tok["token_state"] == "expiring"
    assert tok["token_days_left"] == 3
    assert plain["token_state"] is None
    assert plain["token_days_left"] is None
    # Pre-existing contract intact on both entries.
    for e in (tok, plain):
        assert e["owner"] == "alice"
        assert e["branch"] == "main"
        # The REAL remote is passed through — never synthesized, never absent
        # when generation.yaml carries it (provider-diff review B5).
        assert e["repo_url"] == f"https://git.corp/acme/{e['repo']}.git"


async def test_processed_projects_page_and_module_counts(client):
    """Card stat chips (2026-07-10): page_count sums repo-level + per-module
    pages; module_count is None for a single-module/whole-repo wiki and the
    module subdir count for a multi-module one (both poles). faq_count is
    present (None when no FAQ db is set up)."""
    import os
    from api import wiki_storage

    # Whole-repo wiki: 2 repo-level pages, no modules/ dir.
    solo_dir = wiki_storage.get_storage_dir("alice", "solo", "local", "en", "main")
    wiki_storage.update_generation_yaml_safe(
        solo_dir,
        updates={"init": {"owner": "alice", "repo": "solo",
                          "repo_type": "local", "language": "en",
                          "branch": "main"}},
    )
    os.makedirs(os.path.join(solo_dir, "pages"), exist_ok=True)
    for pid in ("overview", "architecture"):
        with open(os.path.join(solo_dir, "pages", f"{pid}.md"), "w") as f:
            f.write("# page\n")
    # An INDEX.md in pages/ must NOT be counted as a content page.
    with open(os.path.join(solo_dir, "pages", "INDEX.md"), "w") as f:
        f.write("# index\n")

    # Multi-module wiki: 1 repo-level page + 2 modules with 2 + 1 pages.
    multi_dir = wiki_storage.get_storage_dir("alice", "multi", "local", "en", "main")
    wiki_storage.update_generation_yaml_safe(
        multi_dir,
        updates={"init": {"owner": "alice", "repo": "multi",
                          "repo_type": "local", "language": "en",
                          "branch": "main"}},
    )
    os.makedirs(os.path.join(multi_dir, "pages"), exist_ok=True)
    with open(os.path.join(multi_dir, "pages", "index.md"), "w") as f:
        f.write("# repo index\n")
    for mod, pages in (("core", ("a", "b")), ("api", ("c",))):
        pdir = os.path.join(multi_dir, "modules", mod, "pages")
        os.makedirs(pdir, exist_ok=True)
        for pid in pages:
            with open(os.path.join(pdir, f"{pid}.md"), "w") as f:
                f.write("# m page\n")

    resp = await client.get("/api/processed_projects")
    assert resp.status_code == 200
    body = resp.json()
    solo = next(e for e in body if e["repo"] == "solo")
    multi = next(e for e in body if e["repo"] == "multi")

    # solo: 2 content pages (INDEX.md excluded), no module chip.
    assert solo["page_count"] == 2
    assert solo["module_count"] is None
    # multi: 1 repo page + 2 + 1 module pages = 4; 2 modules.
    assert multi["page_count"] == 4
    assert multi["module_count"] == 2

    # faq_count is part of the contract on every entry (None with no FAQ db).
    for e in (solo, multi):
        assert "faq_count" in e
        assert e["faq_count"] is None or isinstance(e["faq_count"], int)


def test_processed_project_entry_contract_covers_frontend_fields():
    """FE↔BE contract: the ProcessedProjects card's `ProcessedProject`
    interface (src/components/ProcessedProjects.tsx) declares these fields off
    each entry (most are rendered; `description` is declared but not shown). If
    the backend model ever renames/drops one, the card silently breaks — pin
    the set here so that regression fails loudly. (Additions to the model are
    fine; this only asserts the declared names remain present.)"""
    from api.api import ProcessedProjectEntry
    fe_consumed = {
        "id", "owner", "repo", "name", "repo_type", "submittedAt", "language",
        "branch", "subfolder", "title", "description", "git", "repo_url",
        "local_path", "auto_update", "token_state", "token_days_left",
        "page_count", "module_count", "faq_count",
    }
    model_fields = set(ProcessedProjectEntry.model_fields)
    missing = fe_consumed - model_fields
    assert not missing, f"backend model dropped FE-consumed fields: {missing}"
    # The three stat-chip counts specifically are Optional[int].
    for f in ("page_count", "module_count", "faq_count"):
        assert f in model_fields


async def test_processed_projects_generating_badge_fields(client, app):
    """Live-generation badge (2026-07-18): an entry whose wiki has an ACTIVE
    GENERATE_WIKI job carries generating=True (+ live pages, + paused flag
    when RATE_LIMITED); an entry without one stays None/absent (both poles)."""
    from api import wiki_storage
    from api.job_model import (
        JobStatus, JobType, Priority, TriggerType, make_repo_key, now_aware,
    )
    from datetime import timedelta

    from api.api import _get_store
    store = _get_store()  # lazily binds app.state.store, same as the endpoint

    # Pole 1: wiki WITH an active (RATE_LIMITED) generate job.
    wiki_storage.update_generation_yaml_safe(
        wiki_storage.get_storage_dir("alice", "genning", "local", "en", "main"),
        updates={"init": {"owner": "alice", "repo": "genning",
                          "repo_type": "local", "language": "en",
                          "branch": "main"}},
    )
    rk = make_repo_key("local", "alice", "genning", "en", "main")
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=rk,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription",
        params={"owner": "alice", "repo": "genning", "repo_type": "local",
                "language": "en", "branch": "main", "local_path": "/tmp/x"},
    )
    from api.job_model import JobProgress
    await store.transition(job.job_id, JobStatus.RUNNING)
    await store.update_progress(job.job_id, JobProgress(
        pages_total=10, pages_completed=7, steps_total=1, steps_done=0,
        current_step="Module x", pages_done=[]))
    await store.transition(
        job.job_id, JobStatus.RATE_LIMITED, resume_context={},
        retry_at=now_aware() + timedelta(hours=1))

    # Pole 2: wiki WITHOUT any generate job.
    wiki_storage.update_generation_yaml_safe(
        wiki_storage.get_storage_dir("alice", "idle", "local", "en", "main"),
        updates={"init": {"owner": "alice", "repo": "idle",
                          "repo_type": "local", "language": "en",
                          "branch": "main"}},
    )

    resp = await client.get("/api/processed_projects")
    assert resp.status_code == 200
    body = resp.json()
    genning = next(e for e in body if e["repo"] == "genning")
    idle = next(e for e in body if e["repo"] == "idle")

    assert genning["generating"] is True
    assert genning["generating_paused"] is True
    assert genning["generating_pages"] == 7
    assert not idle.get("generating")
    assert not idle.get("generating_paused")

    # Pole 3: RUNNING (not paused) — badge on, paused off.
    await store.transition(job.job_id, JobStatus.PENDING)
    await store.transition(job.job_id, JobStatus.RUNNING)
    body = (await client.get("/api/processed_projects")).json()
    genning = next(e for e in body if e["repo"] == "genning")
    assert genning["generating"] is True
    assert genning["generating_paused"] is False

    # Pole 4: newest job terminal (COMPLETED) — badge disappears.
    await store.transition(job.job_id, JobStatus.COMPLETED)
    body = (await client.get("/api/processed_projects")).json()
    genning = next(e for e in body if e["repo"] == "genning")
    assert not genning.get("generating")

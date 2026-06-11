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

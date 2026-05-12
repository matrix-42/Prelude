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

    Verifies the populated-list shape: each entry has the expected fields.
    """
    from api import wiki_storage
    structure = {
        "id": "wiki", "title": "Test Wiki", "description": "test fixture",
        "pages": [{"id": "p1", "title": "P1", "filePaths": [],
                   "importance": "low", "relatedPages": []}],
    }
    wiki_storage.save_manifest(
        owner="alice", repo="myrepo", repo_type="local", language="en",
        wiki_structure=structure, provider="claude-code-subscription",
        model="sonnet",
    )
    wiki_storage.save_page(
        owner="alice", repo="myrepo", repo_type="local", language="en",
        page_id="p1", content="# P1",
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

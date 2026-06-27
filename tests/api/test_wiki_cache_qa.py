"""[NOW] /api/wiki_cache GET/POST/DELETE — TEST_COVERAGE.md §3.5.

CRUD on the on-disk wiki cache; round-trip persistence.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


# Phase 4 E (no backward compat): /api/wiki_cache REQUIRES a `branch`
# query param. Tests carry `branch=main` so the cache is keyed under
# the 5-part branch-aware path.
CACHE_PARAMS = {
    "owner": "alice", "repo": "myrepo",
    "repo_type": "local", "language": "en",
    "branch": "main",
}


def _store_payload() -> dict:
    return {
        "repo": {"owner": "alice", "repo": "myrepo", "type": "local",
                 "localPath": "/tmp/x"},
        "language": "en",
        "branch": "main",
        "wiki_structure": {
            "id": "wiki", "title": "Test", "description": "test fixture",
            "pages": [
                {"id": "intro", "title": "Intro",
                 "content": "# Intro\n\nWelcome.",
                 "filePaths": ["README.md"], "importance": "high",
                 "relatedPages": []},
            ],
        },
        "generated_pages": {
            "intro": {"id": "intro", "title": "Intro",
                      "content": "# Intro\n\nWelcome.",
                      "filePaths": ["README.md"], "importance": "high",
                      "relatedPages": []},
        },
        "provider": "claude-code-subscription",
        "model": "sonnet",
    }


async def test_get_wiki_cache_returns_null_when_not_generated(client):
    resp = await client.get("/api/wiki_cache", params=CACHE_PARAMS)
    assert resp.status_code == 200
    assert resp.json() is None


async def test_post_then_get_wiki_cache_round_trip(client):
    save = await client.post("/api/wiki_cache", json=_store_payload())
    assert save.status_code == 200, save.text

    fetched = await client.get("/api/wiki_cache", params=CACHE_PARAMS)
    assert fetched.status_code == 200
    body = fetched.json()
    assert body is not None
    assert body["wiki_structure"]["title"] == "Myrepo"
    # Pages are namespaced as {module}__{page_id} in the multi-module layout
    assert "myrepo__intro" in body["generated_pages"]
    assert body["generated_pages"]["myrepo__intro"]["content"] == "# Intro\n\nWelcome."


async def test_delete_wiki_cache_round_trips_to_null(client):
    save = await client.post("/api/wiki_cache", json=_store_payload())
    assert save.status_code == 200, save.text

    delete = await client.delete("/api/wiki_cache", params=CACHE_PARAMS)
    assert delete.status_code == 200

    fetched = await client.get("/api/wiki_cache", params=CACHE_PARAMS)
    assert fetched.status_code == 200
    assert fetched.json() is None


async def test_delete_unknown_cache_returns_404(client):
    resp = await client.delete("/api/wiki_cache", params=CACHE_PARAMS)
    assert resp.status_code == 404


async def test_post_missing_required_field_returns_422(client):
    resp = await client.post("/api/wiki_cache", json={"language": "en"})
    assert resp.status_code == 422


async def test_post_without_branch_returns_400(client):
    """Branch-as-identity: a valid payload with no `branch` is rejected
    with 400 (not a generic 500 from make_repo_key raising) — there are
    no branchless wiki cache writes."""
    payload = _store_payload()
    payload.pop("branch", None)
    resp = await client.post("/api/wiki_cache", json=payload)
    assert resp.status_code == 400, resp.text
    assert "branch" in resp.text.lower()

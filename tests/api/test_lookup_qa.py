"""[NOW] /api/wiki/lookup/* — TEST_COVERAGE.md §3.4.

External-consumer (Claude Code skills, MCP servers) read endpoints
backed by the on-disk wiki cache.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


KEY = "local__alice__myrepo__en"


def _seed_wiki():
    from api import wiki_storage
    structure = {
        "id": "wiki", "title": "Test", "description": "test fixture",
        "pages": [
            {"id": "intro", "title": "Intro", "filePaths": ["README.md"],
             "importance": "high", "relatedPages": ["arch"]},
            {"id": "arch", "title": "Architecture", "filePaths": [],
             "importance": "high", "relatedPages": []},
        ],
    }
    wiki_storage.save_manifest(
        owner="alice", repo="myrepo", repo_type="local", language="en",
        wiki_structure=structure, provider="claude-code-subscription",
        model="sonnet",
    )
    wiki_storage.save_page("alice", "myrepo", "local", "en",
                           "intro", "# Intro\n\nWelcome to the wiki.")
    wiki_storage.save_page("alice", "myrepo", "local", "en",
                           "arch", "# Architecture\n\nDesign details here.")


async def test_lookup_list_all_returns_wikis(client):
    _seed_wiki()
    resp = await client.get("/api/wiki/lookup/list")
    assert resp.status_code == 200
    body = resp.json()
    assert "wikis" in body
    assert isinstance(body["wikis"], list)


async def test_lookup_list_known_key_returns_manifest(client):
    _seed_wiki()
    resp = await client.get(f"/api/wiki/lookup/list/{KEY}")
    assert resp.status_code == 200
    body = resp.json()
    assert "wiki_structure" in body
    pages = body["wiki_structure"]["pages"]
    page_ids = {p["id"] for p in pages}
    assert {"intro", "arch"}.issubset(page_ids)


async def test_lookup_list_unknown_key_returns_404(client):
    resp = await client.get("/api/wiki/lookup/list/local__nobody__nothing__en")
    assert resp.status_code == 404


async def test_lookup_list_malformed_key_returns_400(client):
    resp = await client.get("/api/wiki/lookup/list/not-a-key")
    assert resp.status_code == 400


async def test_lookup_page_returns_markdown(client):
    _seed_wiki()
    resp = await client.get(f"/api/wiki/lookup/page/{KEY}/intro")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/markdown")
    assert "# Intro" in resp.text


async def test_lookup_page_unknown_id_returns_404(client):
    _seed_wiki()
    resp = await client.get(f"/api/wiki/lookup/page/{KEY}/does-not-exist")
    assert resp.status_code == 404


async def test_lookup_search_returns_results(client):
    _seed_wiki()
    resp = await client.get(f"/api/wiki/lookup/search/{KEY}",
                            params={"q": "Architecture"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["query"] == "Architecture"
    assert "results" in body and "total" in body


async def test_lookup_search_missing_q_returns_422(client):
    resp = await client.get(f"/api/wiki/lookup/search/{KEY}")
    assert resp.status_code == 422

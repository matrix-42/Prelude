"""[NOW] /api/wiki/lookup/* — TEST_COVERAGE.md §3.4.

External-consumer (Claude Code skills, MCP servers) read endpoints
backed by the on-disk wiki cache.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


KEY = "local__alice__myrepo__en"
MOD = "myrepo"


def _seed_wiki():
    """Create a minimal multi-module wiki fixture with one synthetic root module."""
    import os
    import yaml as _yaml
    from api import wiki_storage

    storage_dir = wiki_storage.get_storage_dir("alice", "myrepo", "local", "en")
    os.makedirs(storage_dir, exist_ok=True)

    # generation.yaml — required by read_manifest / read_full_wiki_multi
    gen = {"init": {"owner": "alice", "repo": "myrepo", "repo_type": "local", "language": "en"}}
    with open(os.path.join(storage_dir, "generation.yaml"), "w") as f:
        _yaml.safe_dump(gen, f)

    # Module pages
    mod_pages_dir = os.path.join(storage_dir, "modules", MOD, "pages")
    os.makedirs(mod_pages_dir, exist_ok=True)
    with open(os.path.join(mod_pages_dir, "intro.md"), "w") as f:
        f.write("# Intro\n\nWelcome to the wiki.")
    with open(os.path.join(mod_pages_dir, "arch.md"), "w") as f:
        f.write("# Architecture\n\nDesign details here.")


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
    assert {f"{MOD}__intro", f"{MOD}__arch"}.issubset(page_ids)


async def test_lookup_list_unknown_key_returns_404(client):
    resp = await client.get("/api/wiki/lookup/list/local__nobody__nothing__en")
    assert resp.status_code == 404


async def test_lookup_list_malformed_key_returns_400(client):
    resp = await client.get("/api/wiki/lookup/list/not-a-key")
    assert resp.status_code == 400


async def test_lookup_page_returns_markdown(client):
    _seed_wiki()
    resp = await client.get(f"/api/wiki/lookup/page/{KEY}/{MOD}__intro")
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

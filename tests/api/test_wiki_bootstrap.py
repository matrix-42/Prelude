"""GET /api/wiki/bootstrap — the U14e structure-first bootstrap contract
(docs/PERF_BOOTSTRAP_PLAN.md).

Contract:
- Returns the full NAVIGATION model (pages/sections metadata) WITHOUT page
  bodies (page entries carry content=''; no generated_pages map).
- `initial_page` inlines exactly one page's content: the requested ?page=
  when valid, else the first structure page.
- `is_complete` is manifest-vs-disk truth: a manifest-declared page missing
  on disk flips it false (partial generations must not read as complete).
- `revision` reflects generation time (+ FAQ revision when present).
- Missing wiki → 200 null (same contract as /api/wiki_cache).
- branch is required; unsafe subfolders are 400 (shared identity rules).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from api import wiki_storage

pytestmark = pytest.mark.api


OWNER = "boots"
REPO = "bsrepo"
REPO_TYPE = "local"
LANG = "en"
BRANCH = "main"


def _seed(storage_dir: Path, *, pages: dict[str, str],
          declared_extra: list[str] = (), generated_at: str = "2026-07-13T00:00:00Z"):
    """Seed a minimal multi-module wiki: `pages` maps stem -> body; the
    manifest declares all seeded stems PLUS `declared_extra` (which get no
    file — the incompleteness signal)."""
    storage_dir.mkdir(parents=True, exist_ok=True)
    with (storage_dir / "generation.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump({
            "init": {"owner": OWNER, "repo": REPO,
                     "repo_type": REPO_TYPE, "language": LANG},
            "git": {"generated_at": generated_at, "branch": BRANCH},
        }, f)
    mod_dir = storage_dir / "modules" / REPO
    (mod_dir / "pages").mkdir(parents=True, exist_ok=True)
    declared = [{"id": stem, "title": stem.title(), "filePaths": [],
                 "importance": "high", "relatedPages": []}
                for stem in list(pages) + list(declared_extra)]
    with (mod_dir / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump({"wiki_structure": {"id": REPO, "title": REPO,
                                      "pages": declared}}, f)
    for stem, body in pages.items():
        (mod_dir / "pages" / f"{stem}.md").write_text(
            f"# {stem.title()}\n\n{body}\n", encoding="utf-8")


def _dir() -> Path:
    return Path(wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH))


async def test_bootstrap_structure_without_bodies(client):
    _seed(_dir(), pages={"alpha": "AAA body", "beta": "BBB body"})
    resp = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH,
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body is not None
    ids = [p["id"] for p in body["wiki_structure"]["pages"]]
    assert f"{REPO}__alpha" in ids and f"{REPO}__beta" in ids
    # NO page bodies in the structure...
    assert all(p.get("content", "") == "" for p in body["wiki_structure"]["pages"])
    # ...and no generated_pages map at all.
    assert "generated_pages" not in body
    # Nav titles still resolved (H1 wins).
    titles = {p["id"]: p["title"] for p in body["wiki_structure"]["pages"]}
    assert titles[f"{REPO}__alpha"] == "Alpha"
    assert body["is_complete"] is True
    assert body["revision"] == "2026-07-13T00:00:00Z"
    assert body["git"]["branch"] == BRANCH
    # repo_key contract: same maker as /api/branch/canonical — the client
    # uses it for page lookups without a second canonical resolve.
    from api.job_model import make_repo_key
    assert body["repo_key"] == make_repo_key(
        REPO_TYPE, OWNER, REPO, LANG, BRANCH, "")


async def test_bootstrap_initial_page_default_and_requested(client):
    _seed(_dir(), pages={"alpha": "AAA body", "beta": "BBB body"})
    # Default: the first structure page's content is inlined.
    r1 = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH,
    })
    b1 = r1.json()
    assert b1["initial_page"]["id"] == b1["wiki_structure"]["pages"][0]["id"]
    assert "body" in b1["initial_page"]["content"]
    # Requested page wins.
    r2 = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "page": f"{REPO}__beta",
    })
    assert r2.json()["initial_page"] == {
        "id": f"{REPO}__beta", "content": "# Beta\n\nBBB body\n",
    }


async def test_bootstrap_page_param_rejects_unknown_and_traversal(client):
    """U14L-008: ?page= is query-controlled — only an exact structure-page id
    is honored; unknown ids AND ../ traversal fall back to the first page
    (never reach the path resolver)."""
    _seed(_dir(), pages={"alpha": "AAA body", "beta": "BBB body"})
    # Plant a file OUTSIDE the wiki dir that a traversal would reach.
    outside = _dir().parent / "secret.md"
    outside.write_text("TOP SECRET", encoding="utf-8")
    first_id = f"{REPO}__alpha"
    for evil in ("../secret", "../../secret", f"{REPO}__../secret",
                 "nope", f"{REPO}__gamma", ""):
        resp = await client.get("/api/wiki/bootstrap", params={
            "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
            "language": LANG, "branch": BRANCH, "page": evil,
        })
        assert resp.status_code == 200, (evil, resp.text)
        ip = resp.json()["initial_page"]
        assert ip is not None and ip["id"] == first_id, (evil, ip)
        assert "TOP SECRET" not in ip["content"]


async def test_bootstrap_partial_generation_is_incomplete(client):
    # Manifest declares 'gamma' but no file exists — a partial generation.
    _seed(_dir(), pages={"alpha": "AAA"}, declared_extra=["gamma"])
    resp = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH,
    })
    assert resp.json()["is_complete"] is False


async def test_bootstrap_missing_wiki_is_null_and_branch_required(client):
    resp = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": "nope", "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH,
    })
    assert resp.status_code == 200
    assert resp.json() is None
    # branch is required (422 from the Query(...) contract).
    r2 = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE, "language": LANG,
    })
    assert r2.status_code == 422
    # Unsafe subfolder → 400.
    r3 = await client.get("/api/wiki/bootstrap", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": "../evil",
    })
    assert r3.status_code == 400

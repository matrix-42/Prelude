"""GET /api/wiki_cache branch-aware lookup (Phase 3 D3).

Contract:
- GET with `branch=...` looks at the 5-part storage dir keyed by
  `b-<branch_id>`.
- GET without `branch` looks at the legacy 4-part storage dir.
- The two paths are DISTINCT (main on the new layout vs. legacy 4-part
  cache for the same repo do not collide).
- Two different branches produce two different storage dirs.

These tests seed the on-disk storage directly (write `generation.yaml`
+ a single page) and then assert the endpoint returns the right wiki
for each branch query.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from api import wiki_storage
from api.job_model import branch_id, make_repo_key


pytestmark = pytest.mark.api


OWNER = "alice"
REPO = "myrepo"
REPO_TYPE = "local"
LANG = "en"


# ---------------------------------------------------------------------------
# Helpers — seed a minimal multi-module wiki on disk under a given dir.
# ---------------------------------------------------------------------------

def _seed_wiki(storage_dir: Path, repo_name: str, page_title: str, page_body: str):
    """Write the smallest valid multi-module wiki at `storage_dir`.

    Mirrors what `save_wiki_cache` / the generator would write:
      <storage_dir>/generation.yaml      with init.{owner,repo,...}
      <storage_dir>/modules/<repo>/manifest.json   minimal
      <storage_dir>/modules/<repo>/pages/intro.md  one page
    """
    storage_dir.mkdir(parents=True, exist_ok=True)
    with (storage_dir / "generation.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump(
            {"init": {"owner": OWNER, "repo": repo_name,
                      "repo_type": REPO_TYPE, "language": LANG}},
            f,
        )
    mod_dir = storage_dir / "modules" / repo_name
    (mod_dir / "pages").mkdir(parents=True, exist_ok=True)
    manifest = {
        "wiki_structure": {
            "id": repo_name, "title": repo_name,
            "pages": [
                {"id": "intro", "title": page_title,
                 "filePaths": [], "importance": "high",
                 "relatedPages": []},
            ],
        },
    }
    with (mod_dir / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(manifest, f)
    with (mod_dir / "pages" / "intro.md").open("w", encoding="utf-8") as f:
        f.write(f"# {page_title}\n\n{page_body}\n")


def _storage_dir_for(branch: str | None) -> Path:
    """Compute the storage dir path the way wiki_storage does."""
    return Path(wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, branch))


# ---------------------------------------------------------------------------
# Paths: branch-aware vs legacy are distinct
# ---------------------------------------------------------------------------

def test_storage_dirs_for_branches_are_distinct():
    """Sanity check — the storage helpers compute different paths for
    legacy (no branch) and each branch-aware variant."""
    legacy = _storage_dir_for(None)
    main = _storage_dir_for("main")
    seven_six = _storage_dir_for("7.6")
    assert legacy != main
    assert main != seven_six
    assert legacy != seven_six
    # branch_id appears literally in the branch-aware dir basename.
    assert branch_id("main") in main.name
    assert branch_id("7.6") in seven_six.name
    # ...and NOT in the legacy 4-part dir.
    assert branch_id("main") not in legacy.name


# ---------------------------------------------------------------------------
# GET ?branch=main → 5-part dir
# ---------------------------------------------------------------------------

async def test_get_wiki_cache_with_branch_reads_5part_dir(client):
    main_dir = _storage_dir_for("main")
    _seed_wiki(main_dir, REPO, "Main Intro", "main branch content")

    resp = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": "main",
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body is not None, "branch-aware cache should be found"
    # The seeded page H1 surfaces through the assembly pipeline.
    intro = body["generated_pages"].get(f"{REPO}__intro")
    assert intro is not None, body
    assert "main branch content" in intro["content"]


async def test_get_wiki_cache_without_branch_returns_400(client):
    """Phase 4 E (no backward compat): /api/wiki_cache REQUIRES a
    `branch` query param. Calling without `branch` is a 400 — no
    legacy 4-part fallback exists.
    """
    legacy_dir = _storage_dir_for(None)
    _seed_wiki(legacy_dir, REPO, "Legacy Intro", "legacy 4-part content")

    resp = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG,
        # no branch
    })
    # FastAPI returns 422 when a required Query param is missing.
    assert resp.status_code in (400, 422), resp.text


# ---------------------------------------------------------------------------
# Distinct branches → distinct caches (no cross-contamination)
# ---------------------------------------------------------------------------

async def test_get_wiki_cache_two_branches_are_isolated(client):
    main_dir = _storage_dir_for("main")
    seven_six_dir = _storage_dir_for("7.6")
    _seed_wiki(main_dir, REPO, "Main Intro", "MAIN-ONLY-MARKER")
    _seed_wiki(seven_six_dir, REPO, "7.6 Intro", "RELEASE-76-MARKER")

    a = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": "main",
    })
    b = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": "7.6",
    })
    assert a.status_code == 200 and b.status_code == 200
    a_body, b_body = a.json(), b.json()
    assert a_body is not None and b_body is not None

    a_content = a_body["generated_pages"][f"{REPO}__intro"]["content"]
    b_content = b_body["generated_pages"][f"{REPO}__intro"]["content"]
    assert "MAIN-ONLY-MARKER" in a_content
    assert "RELEASE-76-MARKER" not in a_content
    assert "RELEASE-76-MARKER" in b_content
    assert "MAIN-ONLY-MARKER" not in b_content


# ---------------------------------------------------------------------------
# Branch-aware lookup does NOT fall through to legacy
# ---------------------------------------------------------------------------

async def test_get_wiki_cache_branch_main_does_not_read_legacy_dir(client):
    """If only the legacy 4-part dir is populated, a GET with
    `branch=main` must NOT return it (otherwise branch identity is
    broken — main and legacy would alias)."""
    legacy_dir = _storage_dir_for(None)
    _seed_wiki(legacy_dir, REPO, "Legacy", "LEGACY-ONLY")

    resp = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": "main",
    })
    assert resp.status_code == 200
    # No 5-part dir on disk → cache is null.
    assert resp.json() is None


async def test_get_wiki_cache_no_branch_returns_400(client):
    """Conversely: even when a branch-aware 5-part dir exists, a GET
    without `branch` is a 400 — there is no way to disambiguate
    which branch the caller wants, so the endpoint requires it."""
    main_dir = _storage_dir_for("main")
    _seed_wiki(main_dir, REPO, "Main", "MAIN-ONLY")

    resp = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG,
    })
    assert resp.status_code in (400, 422), resp.text


# ---------------------------------------------------------------------------
# Storage helper directly (no HTTP) — extra ground-truth check
# ---------------------------------------------------------------------------

def test_make_wiki_key_matches_make_repo_key():
    """`wiki_storage.make_wiki_key` is the single source of truth for the
    on-disk key, and must agree with `job_model.make_repo_key` for both
    branch-aware and legacy shapes (otherwise jobs and storage diverge)."""
    assert (
        wiki_storage.make_wiki_key("local", "alice", "myrepo", "en", "main")
        == make_repo_key("local", "alice", "myrepo", "en", "main")
    )
    assert (
        wiki_storage.make_wiki_key("local", "alice", "myrepo", "en")
        == make_repo_key("local", "alice", "myrepo", "en")
    )

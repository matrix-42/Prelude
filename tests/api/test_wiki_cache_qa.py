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


# ---------------------------------------------------------------------------
# P1 delete-cascade v2: a deleted wiki takes ALL its state with it; refcounted
# resources (clone, faq_config) survive while sibling wikis still use them.
# ---------------------------------------------------------------------------

async def _mk_wiki_family(client, tmp_path):
    """Two wikis of the same repo (branch main + branch dev) sharing one
    clone dir; FAQ rows, analytics, token, conflicts, faq_config for main."""
    import json as _json
    import os
    import yaml
    from api import wiki_storage
    from api.faq_store import FAQStore
    from api.job_model import make_repo_key

    clone = tmp_path / ".prelude" / "clones" / "local__alice__myrepo"
    (clone / ".git").mkdir(parents=True)
    keys = {}
    for branch in ("main", "dev"):
        payload = _store_payload()
        payload["branch"] = branch
        r = await client.post("/api/wiki_cache", json=payload)
        assert r.status_code == 200
        sd = wiki_storage.get_storage_dir("alice", "myrepo", "local", "en",
                                          branch, "")
        with open(os.path.join(sd, "generation.yaml"), "w") as f:
            yaml.safe_dump({"init": {"clone_root": str(clone)}}, f)
        keys[branch] = make_repo_key("local", "alice", "myrepo", "en",
                                     branch, "")
    return clone, keys


async def test_delete_cascade_v2_full_family(client, tmp_path):
    import os
    from api.faq_store import FAQStore, faq_db_path
    from api.faq_config import faq_config_path
    from api.job_model import now_aware
    from api.api import _get_store, _get_analytics_store

    clone, keys = await _mk_wiki_family(client, tmp_path)
    assert keys["main"] != keys["dev"], keys
    import os as _os
    from api import wiki_storage as _ws
    _root = _os.path.join(_ws.get_prelude_root(), "wikicache")
    assert len(_os.listdir(_root)) == 2, _os.listdir(_root)
    fstore = FAQStore()
    store = _get_store()
    astore = _get_analytics_store()
    for rk in keys.values():
        await fstore.create_cluster(rk, "How is tax computed?",
                                    question="How is tax computed?",
                                    event_id=None, run_id="seed",
                                    now_iso=now_aware().isoformat())
        await store.put_secret_ct(rk, "token", b"ciphertext")
        await store.report_conflict(
            repo_key=rk, page_id="intro", wiki_claim="claim X",
            source_ref="README.md:1")
    cfgp = faq_config_path("local", "alice", "myrepo")
    os.makedirs(os.path.dirname(cfgp), exist_ok=True)
    with open(cfgp, "w") as f:
        f.write("faq:\n  enabled: true\n")

    # Delete branch main → its state gone; dev + shared resources survive.
    r = await client.delete("/api/wiki_cache",
                      params={**CACHE_PARAMS, "branch": "main"})
    assert r.status_code == 200
    body = r.json()
    assert body["cascade_partial_failure"] is False, body["cascade"]
    assert clone.is_dir(), body["cascade"]               # dev still uses it
    assert os.path.isfile(cfgp)                          # repo has dev wiki
    assert (await fstore.list_clusters(keys["main"])) == []
    assert len(await fstore.list_clusters(keys["dev"])) == 1
    assert not await store.has_secret(keys["main"], "token")
    assert await store.has_secret(keys["dev"], "token")
    conflicts_main = await store.list_conflicts(repo_key=keys["main"])
    conflicts_dev = await store.list_conflicts(repo_key=keys["dev"])
    assert conflicts_main == [] and len(conflicts_dev) == 1

    # Delete branch dev (the last wiki) → refcounted resources go too.
    r = await client.delete("/api/wiki_cache",
                      params={**CACHE_PARAMS, "branch": "dev"})
    assert r.status_code == 200
    body = r.json()
    assert body["cascade_partial_failure"] is False, body["cascade"]
    assert body["cascade"]["clone"] == "ok removed"
    assert not clone.exists()
    assert not os.path.isfile(cfgp)
    assert (await fstore.list_clusters(keys["dev"])) == []


async def test_delete_cascade_never_touches_user_source_path(client, tmp_path):
    """A local_path onboard's generation.yaml points at USER SOURCE outside
    ~/.prelude/clones — the cascade must refuse to delete it even when no
    sibling references it."""
    import os
    import yaml
    from api import wiki_storage
    user_src = tmp_path / "user-project"
    (user_src / ".git").mkdir(parents=True)
    payload = _store_payload()
    r = await client.post("/api/wiki_cache", json=payload)
    assert r.status_code == 200
    sd = wiki_storage.get_storage_dir("alice", "myrepo", "local", "en",
                                      "main", "")
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        yaml.safe_dump({"init": {"clone_root": str(user_src)}}, f)
    r = await client.delete("/api/wiki_cache", params=CACHE_PARAMS)
    assert r.status_code == 200
    assert r.json()["cascade"]["clone"].startswith("kept (outside")
    assert user_src.is_dir()                             # untouched


async def test_delete_cascade_subfolder_sibling_shares_clone(client, tmp_path):
    """USER emphasis: whole-repo and subfolder-scoped wikis of the SAME
    (repo, branch) share one clone. Deleting one scope keeps the clone and
    the sibling untouched; deleting the last scope removes the clone."""
    import json as _json
    import os
    import yaml
    from api import wiki_storage

    clone = tmp_path / ".prelude" / "clones" / "local__alice__myrepo"
    (clone / ".git").mkdir(parents=True)
    # Whole-repo wiki via the API; subfolder sibling built directly on disk
    # (the cascade is agnostic to how a wiki was onboarded).
    r = await client.post("/api/wiki_cache", json=_store_payload())
    assert r.status_code == 200
    for sub in ("", "svc/api"):
        sd = wiki_storage.get_storage_dir("alice", "myrepo", "local", "en",
                                          "main", sub)
        os.makedirs(sd, exist_ok=True)
        with open(os.path.join(sd, "generation.yaml"), "w") as f:
            yaml.safe_dump({"init": {"clone_root": str(clone),
                                     "subfolder": sub}}, f)
        if sub:
            with open(os.path.join(sd, "manifest.json"), "w") as f:
                _json.dump({"wiki_structure": {"pages": []}}, f)

    # Delete the WHOLE-REPO scope → subfolder sibling still references clone.
    r = await client.delete("/api/wiki_cache", params=CACHE_PARAMS)
    assert r.status_code == 200
    body = r.json()
    assert body["cascade"]["clone"].startswith("kept (referenced"), body["cascade"]
    assert clone.is_dir()
    sub_dir = wiki_storage.get_storage_dir("alice", "myrepo", "local", "en",
                                           "main", "svc/api")
    assert os.path.isdir(sub_dir)                     # sibling untouched

    # Delete the subfolder scope (the last wiki) → clone goes.
    r = await client.delete("/api/wiki_cache",
                            params={**CACHE_PARAMS, "subfolder": "svc/api"})
    assert r.status_code == 200
    body = r.json()
    assert body["cascade"]["clone"] == "ok removed", body["cascade"]
    assert not clone.exists()

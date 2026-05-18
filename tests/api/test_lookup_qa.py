"""[NOW] /api/wiki/lookup/* — TEST_COVERAGE.md §3.4.

External-consumer (Claude Code skills, MCP servers) read endpoints
backed by the on-disk wiki cache.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


# Phase 4 E (no backward compat): /api/wiki/lookup/* require 5-part
# branch-aware keys. The fixture seeds under a `main` branch.
from api.job_model import make_repo_key
BRANCH = "main"
KEY = make_repo_key("local", "alice", "myrepo", "en", BRANCH)
MOD = "myrepo"


def _seed_wiki():
    """Create a minimal multi-module wiki fixture under the 5-part
    branch-aware storage dir for `branch=main`."""
    import os
    import yaml as _yaml
    from api import wiki_storage

    storage_dir = wiki_storage.get_storage_dir(
        "alice", "myrepo", "local", "en", BRANCH,
    )
    os.makedirs(storage_dir, exist_ok=True)

    # generation.yaml — required by read_manifest / read_full_wiki_multi
    gen = {"init": {"owner": "alice", "repo": "myrepo", "repo_type": "local",
                    "language": "en", "branch": BRANCH}}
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
    """Phase 4 E: unknown 5-part keys return 404 (legacy 4-part keys
    are rejected at the perimeter with 400 in a sibling test)."""
    unknown = make_repo_key("local", "nobody", "nothing", "en", "main")
    resp = await client.get(f"/api/wiki/lookup/list/{unknown}")
    assert resp.status_code == 404


async def test_lookup_list_4part_key_returns_400(client):
    """Phase 4 E (no backward compat): a 4-part legacy key on any
    lookup endpoint is rejected with 400 — no silent alias to the
    legacy on-disk path."""
    resp = await client.get("/api/wiki/lookup/list/local__nobody__nothing__en")
    assert resp.status_code == 400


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


# ---------------------------------------------------------------------------
# Phase 4 BLOCK A1: lookup endpoints must FAIL CLOSED on 5-part keys whose
# branch metadata is missing or corrupt. They MUST NOT silently fall back
# to the legacy 4-part storage dir (that would alias unrelated wikis).
# ---------------------------------------------------------------------------

from api.job_model import branch_id as _branch_id


def _seed_branched_wiki(branch_name: str = "7.6"):
    """Like _seed_wiki() but the storage dir is the 5-part branch-aware
    form, and generation.yaml carries init.branch."""
    import os
    import yaml as _yaml
    from api import wiki_storage

    storage_dir = wiki_storage.get_storage_dir(
        "alice", "myrepo", "local", "en", branch_name,
    )
    os.makedirs(storage_dir, exist_ok=True)
    gen = {
        "init": {
            "owner": "alice", "repo": "myrepo",
            "repo_type": "local", "language": "en",
            "branch": branch_name,
        },
    }
    with open(os.path.join(storage_dir, "generation.yaml"), "w") as f:
        _yaml.safe_dump(gen, f)
    mod_pages_dir = os.path.join(storage_dir, "modules", MOD, "pages")
    os.makedirs(mod_pages_dir, exist_ok=True)
    with open(os.path.join(mod_pages_dir, "intro.md"), "w") as f:
        f.write(f"# Intro {branch_name}\n\nbranch={branch_name}")
    return storage_dir


def _five_part_key(branch_name: str) -> str:
    return f"local__alice__myrepo__{_branch_id(branch_name)}__en"


async def test_lookup_5part_key_resolves_branch_dir(client):
    """Positive control: a well-formed 5-part key with generation.yaml
    returns the BRANCH's wiki, not the legacy dir."""
    _seed_wiki()  # legacy 4-part dir
    _seed_branched_wiki("7.6")
    key5 = _five_part_key("7.6")
    resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    assert resp.status_code == 200
    body = resp.json()
    pages = body["wiki_structure"]["pages"]
    page_ids = {p["id"] for p in pages}
    assert f"{MOD}__intro" in page_ids


async def test_lookup_5part_missing_genyaml_returns_404_not_alias(client):
    """The branch storage dir exists but lacks generation.yaml. Reading
    the wiki MUST 404 — falling back to the legacy 4-part dir would
    silently alias a different wiki."""
    import os
    import shutil

    _seed_wiki()  # populate the legacy 4-part dir
    sd = _seed_branched_wiki("9.9")
    os.remove(os.path.join(sd, "generation.yaml"))
    key5 = _five_part_key("9.9")

    resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    assert resp.status_code == 404, (
        f"Expected 404 fail-closed (no silent alias to legacy dir); "
        f"got {resp.status_code}: {resp.text[:200]}"
    )

    # cleanup so the next test starts clean
    shutil.rmtree(sd, ignore_errors=True)


async def test_lookup_5part_corrupt_genyaml_returns_404(client):
    """generation.yaml exists but is unparseable. Same fail-closed rule."""
    import os
    import shutil

    _seed_wiki()
    sd = _seed_branched_wiki("corrupt")
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        f.write("not: valid: yaml: ::: [\n")
    key5 = _five_part_key("corrupt")

    resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    assert resp.status_code == 404, (
        f"Expected 404 for corrupt generation.yaml; got {resp.status_code}: "
        f"{resp.text[:200]}"
    )
    shutil.rmtree(sd, ignore_errors=True)


async def test_lookup_5part_missing_branch_field_returns_404(client):
    """generation.yaml exists and parses, but has no init.branch or
    git.branch field. Without the human-readable branch we cannot
    safely resolve the storage dir — 404."""
    import os
    import shutil
    import yaml as _yaml

    _seed_wiki()
    sd = _seed_branched_wiki("nobranchfield")
    # Rewrite generation.yaml WITHOUT a branch entry
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        _yaml.safe_dump(
            {"init": {"owner": "alice", "repo": "myrepo",
                      "repo_type": "local", "language": "en"}},
            f,
        )
    key5 = _five_part_key("nobranchfield")

    resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    assert resp.status_code == 404, (
        f"Expected 404 for genyaml lacking init.branch / git.branch; "
        f"got {resp.status_code}: {resp.text[:200]}"
    )
    shutil.rmtree(sd, ignore_errors=True)


async def test_lookup_5part_page_endpoint_also_fails_closed(client):
    """page and search endpoints must respect the same rule as list."""
    import os
    import shutil

    _seed_wiki()
    sd = _seed_branched_wiki("pagefail")
    os.remove(os.path.join(sd, "generation.yaml"))
    key5 = _five_part_key("pagefail")

    page_resp = await client.get(
        f"/api/wiki/lookup/page/{key5}/{MOD}__intro",
    )
    assert page_resp.status_code == 404

    search_resp = await client.get(
        f"/api/wiki/lookup/search/{key5}", params={"q": "Intro"},
    )
    assert search_resp.status_code == 404
    shutil.rmtree(sd, ignore_errors=True)


# Full matrix: all three lookup endpoints × all three failure modes for
# missing branch metadata must return 404 (definitive miss) and never
# silently alias the legacy dir.
import pytest as _pytest


@_pytest.mark.parametrize("endpoint_template", [
    "/api/wiki/lookup/list/{key}",
    "/api/wiki/lookup/page/{key}/" + MOD + "__intro",
    "/api/wiki/lookup/search/{key}?q=Intro",
])
@_pytest.mark.parametrize("breakage", [
    "remove",       # generation.yaml deleted
    "corrupt",      # generation.yaml unparseable
    "no_branch",    # generation.yaml valid but no branch field
])
async def test_lookup_5part_definitive_miss_matrix(
    client, endpoint_template, breakage,
):
    """3 endpoints × 3 definitive-miss breakages: all return 404."""
    import os
    import shutil
    import yaml as _yaml

    _seed_wiki()  # legacy 4-part dir present — this is the alias bait
    branch = f"matrix_{breakage}_{endpoint_template.split('/')[3]}"
    sd = _seed_branched_wiki(branch)
    gen_path = os.path.join(sd, "generation.yaml")
    if breakage == "remove":
        os.remove(gen_path)
    elif breakage == "corrupt":
        with open(gen_path, "w") as f:
            f.write("not: valid: yaml: ::: [\n")
    elif breakage == "no_branch":
        with open(gen_path, "w") as f:
            _yaml.safe_dump(
                {"init": {"owner": "alice", "repo": "myrepo",
                          "repo_type": "local", "language": "en"}},
                f,
            )

    key5 = _five_part_key(branch)
    resp = await client.get(endpoint_template.format(key=key5))
    assert resp.status_code == 404, (
        f"endpoint={endpoint_template} breakage={breakage} expected 404 "
        f"got {resp.status_code}: {resp.text[:200]}"
    )
    shutil.rmtree(sd, ignore_errors=True)


async def test_lookup_5part_transient_fs_error_returns_503(client, monkeypatch):
    """A *transient* OS-level error reading generation.yaml (e.g.
    PermissionError) must NOT mask as 404 — that would lie about
    whether the wiki exists. The contract is 5xx so the operator can
    diagnose."""
    _seed_branched_wiki("transient")
    key5 = _five_part_key("transient")

    from api import wiki_storage as _ws_mod

    real_open = open

    def fake_open(path, *a, **kw):
        if isinstance(path, str) and path.endswith("generation.yaml"):
            raise PermissionError(13, "simulated permission denied")
        return real_open(path, *a, **kw)

    # Patch builtins.open INSIDE wiki_storage's module scope.
    import builtins
    monkeypatch.setattr(builtins, "open", fake_open)
    try:
        resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    finally:
        monkeypatch.setattr(builtins, "open", real_open)

    assert resp.status_code == 503, (
        f"Expected 503 for transient FS error; got {resp.status_code}: "
        f"{resp.text[:200]}"
    )


async def test_lookup_5part_genyaml_branch_mismatch_returns_404(client):
    """Codex-found alias-poisoning hole: if the storage dir for
    `branch_id(A)` contains a `generation.yaml` that claims
    `branch: B`, the lookup MUST NOT silently serve branch B's wiki
    under branch A's key. The recovered branch name must hash back
    to the key's b-<hex> segment, or the lookup fails closed."""
    import os
    import shutil
    import yaml as _yaml

    # Seed the storage dir under branch_id("A") but lie in its
    # generation.yaml saying branch is "B".
    sd = _seed_branched_wiki("A")  # creates dir at branch_id("A")
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        _yaml.safe_dump(
            {"init": {"owner": "alice", "repo": "myrepo",
                      "repo_type": "local", "language": "en",
                      "branch": "B"}},  # mismatch!
            f,
        )
    key5 = _five_part_key("A")

    resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    assert resp.status_code == 404, (
        f"Mismatched branch metadata must 404 (no silent alias); "
        f"got {resp.status_code}: {resp.text[:200]}"
    )
    shutil.rmtree(sd, ignore_errors=True)


async def test_branch_for_key_does_not_pre_stat_with_isfile(client):
    """Regression for codex review: `branch_for_key` must NOT pre-check
    `os.path.isfile()` because stat(2) returns False on BOTH "missing"
    AND "couldn't stat" (e.g. PermissionError on parent dir), which
    would collapse a transient fault into a 404. Instead it must call
    open() directly so the kernel error distinguishes the two cases.
    We verify by making isfile() return False and yet open() succeed —
    a sane implementation should still return the branch."""
    _seed_branched_wiki("nopre_stat")
    key5 = _five_part_key("nopre_stat")

    import os as _os
    real_isfile = _os.path.isfile

    def lying_isfile(p):
        # Pretend the file isn't there even when it is.
        if isinstance(p, str) and p.endswith("generation.yaml"):
            return False
        return real_isfile(p)

    # Verify the contract by patching only isfile. If branch_for_key
    # consults isfile, this test would 404; if it goes straight to
    # open(), the file is read and the branch is recovered.
    from api import wiki_storage as _wsmod
    # Patch isfile in the wiki_storage namespace.
    import unittest.mock as _mock
    with _mock.patch.object(_wsmod.os.path, "isfile", lying_isfile):
        resp = await client.get(f"/api/wiki/lookup/list/{key5}")
    assert resp.status_code == 200, (
        f"branch_for_key should not depend on os.path.isfile pre-check; "
        f"got {resp.status_code}: {resp.text[:200]}"
    )

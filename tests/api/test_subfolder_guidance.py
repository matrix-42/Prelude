"""G-GUIDANCE — guidance is IDENTITY-level (per repo + branch + subfolder).

Implements the CRITICAL must-pass group from docs/SUBFOLDER_WIKI_TEST_PLAN.md.

The clean proof that guidance is keyed by the FULL wiki identity (not repo-level,
not repo+branch-level, not repo+subfolder-level) is a 4-cell matrix over
branch × subfolder of the SAME repo:

    | | root ("")  | subfolder ("fortincm") |
    | main | GA      | GB                     |
    | 7.6  | GC      | GD                     |

All four distinct ⇒ guidance varies with BOTH branch and subfolder.

These tests rely on the autouse `_isolate_env` fixture (tests/api/conftest.py),
which redirects `wiki_guidance.guidance_root()` into a per-test tmp dir — so
reads/writes never touch the real ~/.prelude/guidance.
"""
from __future__ import annotations

import pytest

from api.wiki_guidance import (
    guidance_exists,
    guidance_file_path,
    read_guidance_file,
    write_guidance_file,
)

# Identity coordinates shared by the lib-level tests.
RT, OWNER, REPO = "github", "acme", "acme"

# The 4 identities: (branch, subfolder).
CELLS = [
    ("main", ""),
    ("main", "fortincm"),
    ("7.6", ""),
    ("7.6", "fortincm"),
]
TEXTS = {
    ("main", ""): "GA: whole repo on main",
    ("main", "fortincm"): "GB: fortincm subfolder on main",
    ("7.6", ""): "GC: whole repo on 7.6",
    ("7.6", "fortincm"): "GD: fortincm subfolder on 7.6",
}


# ---------------------------------------------------------------------------
# 4-cell matrix (lib level)
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_matrix_four_cells_distinct_round_trip():
    """Write 4 distinct texts via the identity API; each reads back its own
    value, and all four are pairwise distinct ⇒ full-identity-keyed."""
    for branch, sub in CELLS:
        write_guidance_file(RT, OWNER, REPO, TEXTS[(branch, sub)],
                            branch=branch, subfolder=sub)

    got = {}
    for branch, sub in CELLS:
        got[(branch, sub)] = read_guidance_file(RT, OWNER, REPO,
                                                 branch=branch, subfolder=sub)

    # Each cell reads back exactly its own text.
    for cell in CELLS:
        assert got[cell] == TEXTS[cell], f"cell {cell} mismatch: {got[cell]!r}"

    # All four pairwise-distinct.
    values = [got[c] for c in CELLS]
    assert len(set(values)) == 4, f"expected 4 distinct guidances, got {values!r}"


# ---------------------------------------------------------------------------
# Physical key: 4 distinct files on disk
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_physical_key_four_distinct_files():
    """The 4 cells resolve to 4 distinct on-disk paths (storage is keyed by the
    exact identity, not a coincidental read path)."""
    paths = [
        guidance_file_path(RT, OWNER, REPO, branch=b, subfolder=s)
        for b, s in CELLS
    ]
    assert len({str(p) for p in paths}) == 4, f"paths collide: {[str(p) for p in paths]}"

    # And after writing, four real files exist on disk, all under one common
    # parent dir (the guidance root). We derive the root from the paths
    # themselves rather than re-importing guidance_root(), because the conftest
    # patches the root on the module and a name-import would miss the patch.
    parents = set()
    for (branch, sub), path in zip(CELLS, paths):
        write_guidance_file(RT, OWNER, REPO, TEXTS[(branch, sub)],
                            branch=branch, subfolder=sub)
        assert path.is_file()
        parents.add(str(path.parent))
    assert len(parents) == 1, f"guidance files spread across dirs: {parents}"


# ---------------------------------------------------------------------------
# Edit isolation
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_edit_isolation_other_cells_byte_unchanged():
    """Rewriting one cell leaves the other three files byte-unchanged on disk."""
    for branch, sub in CELLS:
        write_guidance_file(RT, OWNER, REPO, TEXTS[(branch, sub)],
                            branch=branch, subfolder=sub)

    paths = {
        cell: guidance_file_path(RT, OWNER, REPO, branch=cell[0], subfolder=cell[1])
        for cell in CELLS
    }
    before = {cell: paths[cell].read_bytes() for cell in CELLS}

    target = ("main", "fortincm")
    write_guidance_file(RT, OWNER, REPO, "GB EDITED — totally different bytes",
                        branch=target[0], subfolder=target[1])

    # Target changed.
    assert paths[target].read_bytes() != before[target]
    assert read_guidance_file(RT, OWNER, REPO, branch=target[0],
                              subfolder=target[1]) == "GB EDITED — totally different bytes"

    # The other three are byte-identical.
    for cell in CELLS:
        if cell == target:
            continue
        assert paths[cell].read_bytes() == before[cell], f"cell {cell} was disturbed"


# ---------------------------------------------------------------------------
# Lazy migration fallback
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_migration_legacy_fallback_whole_repo_only():
    """A pre-existing LEGACY repo-level file falls back for the WHOLE-REPO wiki
    but is NOT inherited by a subfolder wiki; a fresh identity write shadows it."""
    # Drop a legacy repo-level file directly (today's layout: no branch arg).
    legacy_path = guidance_file_path(RT, OWNER, REPO)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("LEGACY repo-level guidance", encoding="utf-8")

    # Sanity: the legacy path is NOT the identity path for whole-repo/main.
    identity_main = guidance_file_path(RT, OWNER, REPO, branch="main", subfolder="")
    assert str(legacy_path) != str(identity_main)

    # Whole-repo wiki (subfolder=="") falls back to the legacy file.
    assert read_guidance_file(RT, OWNER, REPO, branch="main", subfolder="") == \
        "LEGACY repo-level guidance"

    # A subfolder wiki does NOT inherit the legacy file → empty.
    assert read_guidance_file(RT, OWNER, REPO, branch="main", subfolder="fortincm") == ""

    # Once the whole-repo identity file is written, it SHADOWS the legacy file.
    write_guidance_file(RT, OWNER, REPO, "NEW whole-repo identity guidance",
                        branch="main", subfolder="")
    assert read_guidance_file(RT, OWNER, REPO, branch="main", subfolder="") == \
        "NEW whole-repo identity guidance"
    # The legacy file is left untouched on disk (we shadow, not delete).
    assert legacy_path.read_text(encoding="utf-8") == "LEGACY repo-level guidance"


@pytest.mark.unit
def test_empty_identity_file_shadows_legacy():
    """A whole-repo wiki that INTENTIONALLY cleared its guidance (empty identity
    file) reads back '' — it must NOT silently fall back to a stale legacy file.
    This is the critical default-handling case (Codex blocker #4)."""
    # Pre-existing legacy guidance.
    legacy_path = guidance_file_path(RT, OWNER, REPO)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("STALE legacy guidance", encoding="utf-8")

    # User clears guidance for the whole-repo wiki → empty identity file.
    write_guidance_file(RT, OWNER, REPO, "", branch="main", subfolder="")
    identity_path = guidance_file_path(RT, OWNER, REPO, branch="main", subfolder="")
    assert identity_path.is_file()
    assert identity_path.read_text(encoding="utf-8") == ""

    # Read resolves to the EMPTY identity file, not the legacy one.
    assert read_guidance_file(RT, OWNER, REPO, branch="main", subfolder="") == ""
    # But the identity file physically exists, so `exists` is True.
    assert guidance_exists(RT, OWNER, REPO, branch="main", subfolder="") is True
    # Legacy left intact (no data loss).
    assert legacy_path.read_text(encoding="utf-8") == "STALE legacy guidance"


@pytest.mark.unit
@pytest.mark.parametrize("alias", ["", ".", "/", "./"])
def test_whole_repo_subfolder_aliases_collapse(alias):
    """Whole-repo aliases ('', '.', '/', './') all resolve to the SAME identity
    path — keyed by branch_id alone — and that path differs from the legacy
    repo-level file."""
    from api.job_model import branch_id
    canonical = guidance_file_path(RT, OWNER, REPO, branch="main", subfolder="")
    aliased = guidance_file_path(RT, OWNER, REPO, branch="main", subfolder=alias)
    assert str(aliased) == str(canonical)
    # The scope segment is exactly branch_id (subfolder contributes nothing).
    assert canonical.name == f"{RT}__{OWNER}__{REPO}__{branch_id('main')}.md"
    # Distinct from the legacy repo-level file.
    assert str(canonical) != str(guidance_file_path(RT, OWNER, REPO))


@pytest.mark.unit
def test_subfolder_without_branch_is_rejected_not_legacy_overwrite():
    """A nonempty subfolder with NO branch must RAISE — never silently write the
    legacy repo-level file (which would corrupt whole-repo guidance). A
    subfolder-scoped wiki's identity is (branch + subfolder)."""
    import pytest as _pytest
    # Pre-existing legacy guidance we must not clobber.
    legacy_path = guidance_file_path(RT, OWNER, REPO)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("WHOLE-REPO legacy — must survive", encoding="utf-8")

    with _pytest.raises(ValueError):
        guidance_file_path(RT, OWNER, REPO, branch=None, subfolder="fortincm")
    with _pytest.raises(ValueError):
        write_guidance_file(RT, OWNER, REPO, "evil", branch=None, subfolder="fortincm")
    with _pytest.raises(ValueError):
        read_guidance_file(RT, OWNER, REPO, branch=None, subfolder="fortincm")

    # Legacy file untouched.
    assert legacy_path.read_text(encoding="utf-8") == "WHOLE-REPO legacy — must survive"
    # But branch=None + EMPTY subfolder is the valid back-compat path (no raise).
    assert read_guidance_file(RT, OWNER, REPO, branch=None, subfolder="") == \
        "WHOLE-REPO legacy — must survive"


@pytest.mark.api
async def test_api_subfolder_without_branch_400(client):
    """The guidance endpoints reject subfolder-without-branch with 400, not 500
    or a silent legacy overwrite."""
    body = {"owner": OWNER, "repo": REPO, "repo_type": RT, "subfolder": "fortincm"}
    post = await client.post("/api/wiki/guidance", json={**body, "text": "x"})
    assert post.status_code == 400, post.text
    get = await client.get("/api/wiki/guidance", params=body)
    assert get.status_code == 400, get.text


@pytest.mark.unit
def test_guidance_exists_semantics():
    """`guidance_exists` reflects FILE PRESENCE (identity, or whole-repo legacy
    fallback), independent of emptiness — distinct from 'resolved text empty'."""
    # Nothing written yet.
    assert guidance_exists(RT, OWNER, REPO, branch="main", subfolder="") is False
    assert guidance_exists(RT, OWNER, REPO, branch="main", subfolder="fortincm") is False

    # Legacy file present → whole-repo exists (fallback), subfolder does NOT.
    legacy_path = guidance_file_path(RT, OWNER, REPO)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("legacy", encoding="utf-8")
    assert guidance_exists(RT, OWNER, REPO, branch="main", subfolder="") is True
    assert guidance_exists(RT, OWNER, REPO, branch="main", subfolder="fortincm") is False

    # An empty identity file still counts as existing.
    write_guidance_file(RT, OWNER, REPO, "", branch="7.6", subfolder="lib")
    assert guidance_exists(RT, OWNER, REPO, branch="7.6", subfolder="lib") is True


@pytest.mark.unit
def test_migration_does_not_bleed_across_branches():
    """The legacy fallback applies per-(whole-repo) wiki but a DIFFERENT branch's
    whole-repo wiki, once saved, is independent (fixes the latent cross-branch
    leak)."""
    legacy_path = guidance_file_path(RT, OWNER, REPO)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("LEGACY", encoding="utf-8")

    # Both branches' whole-repo wikis fall back to the same legacy file initially.
    assert read_guidance_file(RT, OWNER, REPO, branch="main", subfolder="") == "LEGACY"
    assert read_guidance_file(RT, OWNER, REPO, branch="7.6", subfolder="") == "LEGACY"

    # Save a branch-specific value on main only.
    write_guidance_file(RT, OWNER, REPO, "MAIN-ONLY", branch="main", subfolder="")
    assert read_guidance_file(RT, OWNER, REPO, branch="main", subfolder="") == "MAIN-ONLY"
    # 7.6 still resolves to legacy (its identity file was never written) — no bleed.
    assert read_guidance_file(RT, OWNER, REPO, branch="7.6", subfolder="") == "LEGACY"


# ---------------------------------------------------------------------------
# No-op: branch=None uses the LEGACY path (back-compat with test_guidance_qa)
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_noop_branch_none_uses_legacy_path():
    """branch=None ⇒ legacy repo-level path ⇒ existing behavior byte-identical."""
    legacy_path = guidance_file_path(RT, OWNER, REPO)        # no branch
    legacy_default = guidance_file_path(RT, OWNER, REPO, branch=None, subfolder="")
    assert str(legacy_path) == str(legacy_default)
    # The legacy filename has exactly 3 "__"-joined segments (no scope segment).
    assert legacy_path.name == f"{RT}__{OWNER}__{REPO}.md"

    write_guidance_file(RT, OWNER, REPO, "legacy write")          # positional, no branch
    assert read_guidance_file(RT, OWNER, REPO) == "legacy write"  # positional read
    assert legacy_path.read_text(encoding="utf-8") == "legacy write"


# ---------------------------------------------------------------------------
# API-level 4-cell (uses the live endpoints)
# ---------------------------------------------------------------------------

@pytest.mark.api
async def test_api_level_distinct_cells_round_trip(client):
    """POST then GET /api/wiki/guidance with branch+subfolder for two cells;
    assert distinct, proving the endpoints thread the identity through."""
    cell_a = {"owner": OWNER, "repo": REPO, "repo_type": RT,
              "branch": "main", "subfolder": ""}
    cell_b = {"owner": OWNER, "repo": REPO, "repo_type": RT,
              "branch": "main", "subfolder": "fortincm"}

    ra = await client.post("/api/wiki/guidance", json={**cell_a, "text": "API-A whole repo"})
    rb = await client.post("/api/wiki/guidance", json={**cell_b, "text": "API-B fortincm"})
    assert ra.status_code == 200, ra.text
    assert rb.status_code == 200, rb.text
    # Distinct storage paths reported by the endpoint.
    assert ra.json()["path"] != rb.json()["path"]

    ga = await client.get("/api/wiki/guidance", params=cell_a)
    gb = await client.get("/api/wiki/guidance", params=cell_b)
    assert ga.json()["text"] == "API-A whole repo"
    assert gb.json()["text"] == "API-B fortincm"
    assert ga.json()["text"] != gb.json()["text"]
    assert ga.json()["exists"] is True and gb.json()["exists"] is True


@pytest.mark.api
async def test_api_level_full_four_cell_matrix(client):
    """The full branch×subfolder matrix over the live endpoints: 4 POSTs to 4
    distinct paths, 4 GETs read back 4 distinct values ⇒ the API threads the
    complete identity, not just one dimension."""
    bodies = {cell: {"owner": OWNER, "repo": REPO, "repo_type": RT,
                     "branch": cell[0], "subfolder": cell[1]} for cell in CELLS}

    paths = {}
    for cell in CELLS:
        r = await client.post("/api/wiki/guidance",
                              json={**bodies[cell], "text": TEXTS[cell]})
        assert r.status_code == 200, r.text
        paths[cell] = r.json()["path"]
    # 4 distinct on-disk paths reported by the endpoint.
    assert len(set(paths.values())) == 4, paths

    got = {}
    for cell in CELLS:
        g = await client.get("/api/wiki/guidance", params=bodies[cell])
        assert g.status_code == 200, g.text
        assert g.json()["exists"] is True
        got[cell] = g.json()["text"]
    for cell in CELLS:
        assert got[cell] == TEXTS[cell]
    assert len(set(got.values())) == 4, got


@pytest.mark.api
async def test_api_unsafe_subfolder_rejected_400(client):
    """The guidance endpoints reject an unsafe subfolder with 400 (not a 500)."""
    bad = {"owner": OWNER, "repo": REPO, "repo_type": RT,
           "branch": "main", "subfolder": "../escape"}
    post = await client.post("/api/wiki/guidance", json={**bad, "text": "x"})
    assert post.status_code == 400, post.text
    get = await client.get("/api/wiki/guidance", params=bad)
    assert get.status_code == 400, get.text


@pytest.mark.api
async def test_api_empty_identity_reports_exists_true(client):
    """An intentionally-cleared (empty) identity file reports exists=True with
    empty text — the API distinguishes 'cleared' from 'absent'."""
    body = {"owner": OWNER, "repo": REPO, "repo_type": RT,
            "branch": "main", "subfolder": "gui"}
    save = await client.post("/api/wiki/guidance", json={**body, "text": ""})
    assert save.status_code == 200, save.text
    get = await client.get("/api/wiki/guidance", params=body)
    assert get.json()["text"] == ""
    assert get.json()["exists"] is True


@pytest.mark.api
async def test_api_subfolder_does_not_inherit_legacy(client):
    """API-level migration semantics: GET for a whole-repo identity falls back to
    a pre-existing legacy file, but a subfolder identity does not inherit it."""
    # Seed a legacy repo-level file directly on disk.
    legacy_path = guidance_file_path(RT, OWNER, REPO)
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text("LEGACY via API test", encoding="utf-8")

    whole = await client.get("/api/wiki/guidance", params={
        "owner": OWNER, "repo": REPO, "repo_type": RT, "branch": "main", "subfolder": ""})
    sub = await client.get("/api/wiki/guidance", params={
        "owner": OWNER, "repo": REPO, "repo_type": RT, "branch": "main",
        "subfolder": "fortincm"})

    assert whole.json()["text"] == "LEGACY via API test"
    assert whole.json()["exists"] is True
    assert sub.json()["text"] == ""
    assert sub.json()["exists"] is False

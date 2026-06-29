"""P2 — subfolder-aware storage + scoped discovery seam.

Covers docs/SUBFOLDER_WIKI_TEST_PLAN.md G-IDENTITY (storage half) + the
deterministic multi-module seam from §0/§1/§1b:

  * get_storage_dir is DISTINCT for a subfolder vs the whole repo (same
    repo+branch), and the whole-repo dir is the GOLDEN literal (no-op contract).
  * subfolder_for_key round-trips through generation.yaml init.subfolder, and
    branch_for_key still recovers the branch (subfolder-aware verify passes).
  * A fixture repo whose subfolder is itself multi-module: discover_modules at
    the SCOPE ROOT finds the subfolder's CHILD modules (full multi-module),
    while discover_modules at the REPO ROOT sees the subfolder as ONE top-level
    module (single layer). Deterministic seam — NO LLM.

These are the P2 acceptance assertions. The byte-identical-when-empty rule is
the iron contract: a whole-repo key/dir must equal the pre-change value.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from api import wiki_storage
from api.job_model import branch_id, make_repo_key, scope_id
from api.wiki_modules import discover_modules

pytestmark = pytest.mark.unit


OWNER = "acme-org"
REPO = "acme"
REPO_TYPE = "github"
LANG = "en"
BRANCH = "main"
SUB = "fortincm"


# ---------------------------------------------------------------------------
# get_storage_dir: subfolder vs whole-repo are DISTINCT; whole-repo == golden
# ---------------------------------------------------------------------------

def test_storage_dir_subfolder_distinct_from_whole_repo():
    whole = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
    whole_empty = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH, "")
    sub = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB)
    sub2 = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH, "gui")

    # Default arg and explicit "" are the SAME dir (no-op contract).
    assert whole == whole_empty
    # Subfolder dir is distinct from whole-repo and from a sibling subfolder.
    assert sub != whole
    assert sub != sub2
    assert sub2 != whole
    # The whole-repo dir basename is the unscoped branch_id key (byte-identical).
    assert os.path.basename(whole) == make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    assert branch_id(BRANCH) in os.path.basename(whole)
    # The subfolder dir basename folds the scope into the segment.
    assert os.path.basename(sub) == make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    assert scope_id(BRANCH, SUB) in os.path.basename(sub)


def test_storage_dir_whole_repo_is_golden(tmp_path, monkeypatch):
    """Golden literal regression (Codex): the whole-repo storage dir for a
    known repo reproduces the pre-change path exactly. Pin the prelude root so
    the assertion is environment-independent."""
    monkeypatch.setattr(wiki_storage, "get_prelude_root", lambda: str(tmp_path))
    got = wiki_storage.get_storage_dir("fortinac", "FortiNAC", "github", "en", "main")
    expected = os.path.join(
        str(tmp_path), "wikicache",
        "github__fortinac__FortiNAC__b-0d6e4079e36703eb__en",
    )
    assert got == expected
    # All whole-repo aliases collapse to the same golden dir.
    for alias in ("", ".", "/"):
        assert wiki_storage.get_storage_dir(
            "fortinac", "FortiNAC", "github", "en", "main", alias) == expected


# ---------------------------------------------------------------------------
# subfolder_for_key / branch_for_key round-trip (subfolder-aware verify)
# ---------------------------------------------------------------------------

def _seed_min_gen_yaml(storage_dir: Path, *, branch: str, subfolder: str):
    storage_dir.mkdir(parents=True, exist_ok=True)
    with (storage_dir / "generation.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump(
            {"init": {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                      "language": LANG, "branch": branch, "subfolder": subfolder}},
            f,
        )


def test_subfolder_for_key_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(wiki_storage, "get_prelude_root", lambda: str(tmp_path))

    # Scoped wiki: write generation.yaml under the SCOPED key's dir.
    sub_key = wiki_storage.make_wiki_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    sub_dir = Path(wiki_storage.get_storage_dir_by_key(sub_key))
    _seed_min_gen_yaml(sub_dir, branch=BRANCH, subfolder=SUB)

    # subfolder_for_key recovers the scope; branch_for_key recovers the branch
    # AND its subfolder-aware verify (scope_id(branch, sub) == key segment) holds.
    assert wiki_storage.subfolder_for_key(sub_key) == SUB
    assert wiki_storage.branch_for_key(sub_key) == BRANCH

    # Whole-repo wiki: no subfolder in init → subfolder_for_key == "", branch ok.
    whole_key = wiki_storage.make_wiki_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    whole_dir = Path(wiki_storage.get_storage_dir_by_key(whole_key))
    _seed_min_gen_yaml(whole_dir, branch=BRANCH, subfolder="")
    assert wiki_storage.subfolder_for_key(whole_key) == ""
    assert wiki_storage.branch_for_key(whole_key) == BRANCH


def test_branch_for_key_rejects_subfolder_mismatch(tmp_path, monkeypatch):
    """If generation.yaml's (branch, subfolder) does not re-hash to the key's
    segment, branch_for_key returns None (corruption/swap guard)."""
    monkeypatch.setattr(wiki_storage, "get_prelude_root", lambda: str(tmp_path))
    sub_key = wiki_storage.make_wiki_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    sub_dir = Path(wiki_storage.get_storage_dir_by_key(sub_key))
    # Seed the WRONG subfolder under the scoped key's dir.
    _seed_min_gen_yaml(sub_dir, branch=BRANCH, subfolder="wrong-folder")
    assert wiki_storage.branch_for_key(sub_key) is None


# ---------------------------------------------------------------------------
# Deterministic multi-module seam: scope_root vs repo_root (NO LLM)
# ---------------------------------------------------------------------------

def _mk_module(parent: Path, name: str, n: int = 6, token: str = "X") -> None:
    d = parent / name
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        (d / f"f{i}.py").write_text(f"# {token}_{i}\nx = {i}\n")


def _acme_fixture(root: Path) -> Path:
    """Model FortiNAC + FortinCM: an outer multi-module repo containing a
    subfolder (`fortincm`) that is ITSELF multi-module."""
    repo = root / "acme"
    repo.mkdir()
    (repo / "README.md").write_text("# acme\n")
    _mk_module(repo, "gui", token="GUI")            # top-level module
    _mk_module(repo, "lib", token="LIB")            # top-level module
    # The subfolder, itself multi-module:
    _mk_module(repo / "fortincm", "common", token="CM_COMMON")
    _mk_module(repo / "fortincm", "device_support", token="CM_DEV")
    _mk_module(repo / "fortincm", "webservice", token="CM_WEB")
    (repo / "fortincm" / "cm_secret.py").write_text("# CM_SECRET\n")
    return repo


def test_discover_modules_root_sees_subfolder_as_one_flat_module(tmp_path):
    repo = _acme_fixture(tmp_path)
    mods = {m["name"] for m in discover_modules(repo)}
    # Root discovery: gui, lib, and fortincm — fortincm is ONE flat top-level
    # module (multi-module is single-layer); its children are NOT top-level.
    assert mods == {"gui", "lib", "fortincm"}
    assert "common" not in mods and "device_support" not in mods


def test_discover_modules_at_scope_root_sees_child_modules(tmp_path):
    repo = _acme_fixture(tmp_path)
    scope_root = repo / "fortincm"   # = clone_root + normalize_subfolder("fortincm")
    mods = {m["name"] for m in discover_modules(scope_root)}
    # Scoped discovery roots at fortincm/ → its three children become modules:
    # full multi-module of the subfolder, exactly like standalone onboarding.
    assert mods == {"common", "device_support", "webservice"}
    # gui/lib live OUTSIDE the scope root → not seen.
    assert "gui" not in mods and "lib" not in mods


def test_scope_root_join_matches_subfolder_dir(tmp_path):
    """The path join used by run_wiki_generation (clone_root + normalized
    subfolder) lands exactly on the subfolder directory."""
    from api.job_model import normalize_subfolder
    repo = _acme_fixture(tmp_path)
    clone_root = str(repo)
    # Aliases all normalize to the same scope_root.
    for alias in ("fortincm", "fortincm/", "./fortincm", "fortincm//"):
        sub = normalize_subfolder(alias)
        scope_root = os.path.join(clone_root, sub) if sub else clone_root
        assert Path(scope_root) == repo / "fortincm"
    # Empty subfolder → scope_root IS the clone root (no-op).
    assert (os.path.join(clone_root, normalize_subfolder("")) if normalize_subfolder("")
            else clone_root) == clone_root


# ---------------------------------------------------------------------------
# FIX B — module-override scope collision: same-named module of two scopes
# (same repo+branch) must get DISTINCT override keys + nested dirs.
# ---------------------------------------------------------------------------

def test_module_repo_name_whole_repo_is_golden():
    # No-op contract: whole-repo parent → module repo name + key unchanged.
    assert wiki_storage.module_scope_tag(BRANCH, "") == ""
    assert wiki_storage.module_repo_name(REPO, "common", BRANCH, "") == "acme_common"
    # Golden literal module key (computed from pre-change make_module_key shape).
    assert (
        wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH)
        == wiki_storage.make_wiki_key("local", OWNER, "acme_common", LANG, BRANCH)
    )
    # Default arg == explicit "" (adding the param changes nothing for callers).
    assert (
        wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH)
        == wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "")
    )


def test_module_override_keys_distinct_across_scopes():
    """Root acme (whole repo) and acme/fortincm both have a `common` module.
    Their override keys (and thus the registered nested dirs) must differ, else
    one sub-job's pages cross-write the other's."""
    root_key = wiki_storage.make_module_key(
        REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "")          # whole repo
    sub_key = wiki_storage.make_module_key(
        REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "fortincm")  # scoped
    sibling_key = wiki_storage.make_module_key(
        REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "gui")       # other scope
    assert root_key != sub_key
    assert sub_key != sibling_key
    assert root_key != sibling_key
    # The whole-repo key is the golden one (unchanged).
    assert root_key == wiki_storage.make_wiki_key("local", OWNER, "acme_common", LANG, BRANCH)


def test_module_override_dirs_distinct_across_scopes(tmp_path, monkeypatch):
    """Through get_storage_dir_by_key, the two scopes' `common` modules resolve
    to DISTINCT default storage dirs (when no override is registered)."""
    monkeypatch.setattr(wiki_storage, "get_prelude_root", lambda: str(tmp_path))
    root_key = wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "")
    sub_key = wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "fortincm")
    assert wiki_storage.get_storage_dir_by_key(root_key) != wiki_storage.get_storage_dir_by_key(sub_key)


def test_module_override_registration_isolated():
    """Registering an override for the scoped `common` must NOT shadow the
    whole-repo `common` (the bug: identical keys → second registration wins)."""
    root_key = wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "")
    sub_key = wiki_storage.make_module_key(REPO_TYPE, OWNER, REPO, "common", LANG, BRANCH, "fortincm")
    try:
        wiki_storage.set_storage_dir_override(root_key, "/tmp/root-common")
        wiki_storage.set_storage_dir_override(sub_key, "/tmp/sub-common")
        assert wiki_storage.get_storage_dir_by_key(root_key) == "/tmp/root-common"
        assert wiki_storage.get_storage_dir_by_key(sub_key) == "/tmp/sub-common"
    finally:
        wiki_storage.clear_storage_dir_override(root_key)
        wiki_storage.clear_storage_dir_override(sub_key)


# ---------------------------------------------------------------------------
# FIX C — symlink containment: an in-repo symlink escaping the clone is rejected.
# Mirrors the realpath-containment check in wiki_generator.run_wiki_generation.
# ---------------------------------------------------------------------------

def _scope_root_or_raise(clone_root: str, subfolder: str) -> str:
    """Re-implementation of the generator's scope_root resolution + symlink
    containment guard (the exact contract under test)."""
    from api.job_model import normalize_subfolder
    norm = normalize_subfolder(subfolder)
    scope_root = os.path.join(clone_root, norm) if norm else clone_root
    if norm:
        if not os.path.isdir(scope_root):
            raise ValueError(f"subfolder {subfolder!r} does not exist")
        real_clone = os.path.realpath(clone_root)
        real_scope = os.path.realpath(scope_root)
        if real_scope != real_clone and not real_scope.startswith(real_clone + os.sep):
            raise ValueError(f"subfolder {subfolder!r} escapes the repo via a symlink")
    return scope_root


def test_symlink_escape_subfolder_rejected(tmp_path):
    clone = tmp_path / "clone"
    (clone / "real").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    # An in-repo symlink `clone/escape` -> ../outside (a real dir outside clone).
    (clone / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes the repo"):
        _scope_root_or_raise(str(clone), "escape")


def test_in_repo_subfolder_accepted(tmp_path):
    clone = tmp_path / "clone"
    (clone / "fortincm").mkdir(parents=True)
    got = _scope_root_or_raise(str(clone), "fortincm")
    assert Path(got) == clone / "fortincm"


def test_symlink_within_repo_accepted(tmp_path):
    """A symlink that stays INSIDE the clone is fine (containment, not a
    blanket symlink ban)."""
    clone = tmp_path / "clone"
    (clone / "real").mkdir(parents=True)
    (clone / "alias").symlink_to(clone / "real", target_is_directory=True)
    got = _scope_root_or_raise(str(clone), "alias")
    # Resolves under the clone → accepted (returns the join path).
    assert Path(got) == clone / "alias"


def test_missing_subfolder_rejected(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    with pytest.raises(ValueError, match="does not exist"):
        _scope_root_or_raise(str(clone), "nope")


# ---------------------------------------------------------------------------
# FIX A — read-side helpers resolve the SCOPED dir for a subfolder wiki.
# ---------------------------------------------------------------------------

def _seed_scoped_multi_module_wiki(tmp_path, monkeypatch, *, subfolder: str, marker: str):
    """Seed a minimal multi-module wiki under the (subfolder-)scoped key dir."""
    monkeypatch.setattr(wiki_storage, "get_prelude_root", lambda: str(tmp_path))
    key = wiki_storage.make_wiki_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, subfolder)
    sd = Path(wiki_storage.get_storage_dir_by_key(key))
    sd.mkdir(parents=True, exist_ok=True)
    with (sd / "generation.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump(
            {"init": {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                      "language": LANG, "branch": BRANCH, "subfolder": subfolder},
             "file_filters": {"excluded_dirs": marker}},
            f,
        )
    mod = sd / "modules" / "common"
    (mod / "pages").mkdir(parents=True, exist_ok=True)
    import json as _json
    with (mod / "manifest.json").open("w", encoding="utf-8") as f:
        _json.dump({"wiki_structure": {"id": REPO, "title": REPO, "pages": [
            {"id": "page-1", "title": "P1", "filePaths": [], "importance": "high",
             "relatedPages": []}]}}, f)
    (mod / "pages" / "page-1.md").write_text(f"# P1\n\n{marker}\n")
    return key, sd


def test_load_file_filters_resolves_scoped_dir(tmp_path, monkeypatch):
    # Seed DIFFERENT filters for whole-repo vs subfolder of the same repo+branch.
    _seed_scoped_multi_module_wiki(tmp_path, monkeypatch, subfolder="", marker="WHOLE_FF")
    _seed_scoped_multi_module_wiki(tmp_path, monkeypatch, subfolder=SUB, marker="SUB_FF")

    whole = wiki_storage.load_file_filters(OWNER, REPO, REPO_TYPE, LANG, BRANCH, "")
    sub = wiki_storage.load_file_filters(OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB)
    assert whole == {"excluded_dirs": "WHOLE_FF"}
    assert sub == {"excluded_dirs": "SUB_FF"}     # scoped read hits the scoped dir


def test_read_full_wiki_resolves_scoped_dir(tmp_path, monkeypatch):
    _seed_scoped_multi_module_wiki(tmp_path, monkeypatch, subfolder="", marker="WHOLE_BODY")
    _seed_scoped_multi_module_wiki(tmp_path, monkeypatch, subfolder=SUB, marker="SUB_BODY")

    whole = wiki_storage.read_full_wiki(OWNER, REPO, REPO_TYPE, LANG, BRANCH, "")
    sub = wiki_storage.read_full_wiki(OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB)
    assert whole is not None and sub is not None
    whole_body = whole["generated_pages"]["common__page-1"]["content"]
    sub_body = sub["generated_pages"]["common__page-1"]["content"]
    assert "WHOLE_BODY" in whole_body and "SUB_BODY" not in whole_body
    assert "SUB_BODY" in sub_body and "WHOLE_BODY" not in sub_body


def test_delete_wiki_scoped_leaves_whole_repo_intact(tmp_path, monkeypatch):
    whole_key, whole_sd = _seed_scoped_multi_module_wiki(
        tmp_path, monkeypatch, subfolder="", marker="W")
    sub_key, sub_sd = _seed_scoped_multi_module_wiki(
        tmp_path, monkeypatch, subfolder=SUB, marker="S")
    assert whole_sd.is_dir() and sub_sd.is_dir()
    # Deleting the SCOPED wiki must not touch the whole-repo dir.
    assert wiki_storage.delete_wiki(OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB) is True
    assert not sub_sd.is_dir()
    assert whole_sd.is_dir()

"""Regression: multi-module generation uses 5-part (branch-aware) keys and
nests module output under the parent's 5-part dir — never a 4-part dir.

Branch-as-identity contract for modules:
- `make_module_key(parent_type, owner, parent_repo, module, lang, branch)`
  produces the SAME 5-part key that the module sub-job's storage calls
  compute (sub-job: repo=f"{parent_repo}_{module}", type="local",
  branch=parent_branch). That identity is what makes the storage-dir
  override redirect the sub-job's writes into the parent's
  `modules/<module>/` dir.
- Every storage helper threads the branch, so a module page/manifest/round
  written by the sub-job lands under the nested dir — and NO top-level
  4-part `wikicache/*__<lang>` dir is ever created.

This locks in the rm-4-part-key work: if any storage helper drops the
branch (computing a 4-part key), the override misses and output leaks to a
top-level 4-part dir — which this test fails on.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from api import wiki_storage
from api.job_model import make_repo_key, _try_split_5part

pytestmark = pytest.mark.api


PARENT_TYPE = "github"
OWNER = "alice"
PARENT_REPO = "monorepo"
MODULE = "modA"
LANG = "en"
BRANCH = "main"


def _cache_root() -> Path:
    return Path(wiki_storage.get_prelude_root()) / "wikicache"


def test_module_key_matches_subjob_storage_key():
    """The override key (make_module_key) must equal the key the sub-job's
    storage calls compute — otherwise the override never matches."""
    override_key = wiki_storage.make_module_key(
        PARENT_TYPE, OWNER, PARENT_REPO, MODULE, LANG, BRANCH,
    )
    subjob_key = wiki_storage.make_wiki_key(
        "local", OWNER, f"{PARENT_REPO}_{MODULE}", LANG, BRANCH,
    )
    assert override_key == subjob_key
    # And it is the 5-part branch-aware shape.
    assert _try_split_5part(override_key) is not None


def test_module_output_nests_under_parent_5part_dir_no_4part():
    """Simulate exactly what the orchestrator + module sub-job do, and
    assert the module's page + manifest + round cache land under the
    parent's 5-part `modules/<module>/` dir — with NO 4-part dir created."""
    # Parent wiki dir (5-part, branch-aware).
    parent_dir = Path(wiki_storage.get_storage_dir(
        OWNER, PARENT_REPO, PARENT_TYPE, LANG, BRANCH,
    ))
    parent_dir.mkdir(parents=True, exist_ok=True)
    assert _try_split_5part(parent_dir.name) is not None, parent_dir.name

    # Orchestrator: redirect the module's 5-part key into parent/modules/<m>/.
    nested = parent_dir / "modules" / MODULE
    nested.mkdir(parents=True, exist_ok=True)
    flat_key = wiki_storage.make_module_key(
        PARENT_TYPE, OWNER, PARENT_REPO, MODULE, LANG, BRANCH,
    )
    wiki_storage.set_storage_dir_override(flat_key, str(nested))
    try:
        # Module sub-job: repo=f"{parent}_{module}", type=local, branch=parent.
        mod_repo = f"{PARENT_REPO}_{MODULE}"
        wiki_storage.save_page(
            OWNER, mod_repo, "local", LANG, "p1", "# P1\n\n" + "x" * 500,
            branch=BRANCH,
        )
        wiki_storage.save_manifest(
            OWNER, mod_repo, "local", LANG,
            wiki_structure={"id": mod_repo, "title": "Mod A",
                            "pages": [{"id": "p1", "title": "P1",
                                       "filePaths": ["modA/a.py"]}]},
            branch=BRANCH,
        )
        wiki_storage.save_round_cache(
            OWNER, mod_repo, "local", LANG, "p1", "round1_api.md",
            "y" * 6000, branch=BRANCH,
        )
        wiki_storage.touch_revised_marker(
            OWNER, mod_repo, "local", LANG, "p1", branch=BRANCH,
        )

        # Reads of the module sub-wiki resolve through the override (as they
        # do during generation, while the override is active).
        assert wiki_storage.read_page(OWNER, mod_repo, "local", LANG, "p1", BRANCH)
        assert wiki_storage.has_revised_marker(
            OWNER, mod_repo, "local", LANG, "p1", BRANCH,
        )
    finally:
        wiki_storage.clear_storage_dir_override(flat_key)

    # Module artifacts nested under the parent 5-part dir.
    assert (nested / "pages" / "p1.md").is_file()
    assert (nested / "manifest.json").is_file()
    assert (nested / "rounds" / "p1" / "round1_api.md").is_file()
    assert (nested / "rounds" / "p1" / "revised.marker").is_file()

    # Source-file index for the PARENT (branch-aware) sees the nested module.
    sources = wiki_storage.read_page_sources(
        OWNER, PARENT_REPO, PARENT_TYPE, LANG, BRANCH,
    )
    assert sources.get(f"{MODULE}__p1") == ["modA/a.py"]

    # CRITICAL: no top-level 4-part dir was created anywhere.
    cache_root = _cache_root()
    top_level = [d for d in os.listdir(cache_root)
                 if (cache_root / d).is_dir()]
    four_part = [d for d in top_level if _try_split_5part(d) is None]
    assert four_part == [], f"unexpected 4-part dir(s): {four_part}"

    # The only top-level dir is the parent's 5-part dir.
    assert top_level == [parent_dir.name], top_level


def test_list_all_wikis_lists_only_the_5part_parent():
    """list_all_wikis surfaces the 5-part parent (driven by its
    generation.yaml / manifest) and never a branchless entry."""
    parent_dir = Path(wiki_storage.get_storage_dir(
        OWNER, PARENT_REPO, PARENT_TYPE, LANG, BRANCH,
    ))
    parent_dir.mkdir(parents=True, exist_ok=True)
    wiki_storage.update_generation_yaml_safe(
        str(parent_dir),
        updates={"init": {"owner": OWNER, "repo": PARENT_REPO,
                          "repo_type": PARENT_TYPE, "language": LANG,
                          "branch": BRANCH}},
    )
    wikis = wiki_storage.list_all_wikis()
    keys = [w["key"] for w in wikis]
    assert parent_dir.name in keys
    # Every listed wiki is 5-part with a recovered branch.
    for w in wikis:
        assert _try_split_5part(w["key"]) is not None
        assert w["branch_id"] is not None

"""Tests for wiki storage unification: is_multi_module_storage,
load_wiki_state, save_wiki_state, and their effect on list_all_wikis
and stale_update baseline helpers.
"""
from __future__ import annotations

import json
import os

import pytest
import yaml

from api import wiki_storage
from api.jobs.stale_update import _baseline_commit, _record_stale_run

pytestmark = pytest.mark.api

OWNER = "alice"
REPO = "myrepo"
REPO_TYPE = "local"
LANG = "en"
# These tests target the low-level wiki_storage helpers. All keys are
# 5-part branch-aware (make_repo_key requires a branch); list_all_wikis
# surfaces only 5-part dirs.
BRANCH = "main"


def _storage_dir() -> str:
    return wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)


def _write_gen_yaml(storage_dir: str, content: dict) -> None:
    path = os.path.join(storage_dir, "generation.yaml")
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(content, f, sort_keys=False)


def _write_manifest(storage_dir: str, content: dict) -> None:
    path = os.path.join(storage_dir, "manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(content, f)


# ---------------------------------------------------------------------------
# is_multi_module_storage — all 4 backward-compat cases
# ---------------------------------------------------------------------------

class TestIsMultiModuleStorage:
    def test_always_returns_true_no_gen_yaml(self, tmp_path):
        """All wikis use multi-module storage — always True regardless of gen yaml."""
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        assert wiki_storage.is_multi_module_storage(d) is True

    def test_type_multi_module_returns_true(self, tmp_path):
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        _write_gen_yaml(d, {"type": "multi_module"})
        assert wiki_storage.is_multi_module_storage(d) is True

    def test_type_single_module_now_returns_true(self, tmp_path):
        """type=single_module in old gen yaml — unified layout still returns True."""
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        _write_gen_yaml(d, {"type": "single_module", "git": {}})
        assert wiki_storage.is_multi_module_storage(d) is True

    def test_no_type_field_returns_true(self, tmp_path):
        """generation.yaml exists but no type field → True."""
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        _write_gen_yaml(d, {"init": {"owner": "x", "repo": "y"}})
        assert wiki_storage.is_multi_module_storage(d) is True


# ---------------------------------------------------------------------------
# load_wiki_state
# ---------------------------------------------------------------------------

class TestLoadWikiState:
    def test_reads_from_generation_yaml(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        _write_gen_yaml(d, {
            "type": "single_module",
            "stale_update_state": {
                "last_run_commit": "abc123",
                "last_run_at": "2026-01-01T00:00:00+00:00",
            },
        })
        state = wiki_storage.load_wiki_state(d)
        assert state["last_run_commit"] == "abc123"

    def test_returns_empty_when_only_manifest_json_exists(self):
        """No generation.yaml → {} (no manifest.json fallback after unification)."""
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        _write_manifest(d, {
            "git": {"commit": "gen-sha"},
            "stale_update_state": {"last_run_commit": "from-manifest"},
        })
        state = wiki_storage.load_wiki_state(d)
        assert state == {}

    def test_returns_empty_dict_when_no_state_recorded(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        _write_gen_yaml(d, {"type": "single_module"})
        assert wiki_storage.load_wiki_state(d) == {}

    def test_returns_empty_dict_when_nothing_exists(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert wiki_storage.load_wiki_state(d) == {}


# ---------------------------------------------------------------------------
# save_wiki_state
# ---------------------------------------------------------------------------

class TestSaveWikiState:
    def test_writes_to_existing_generation_yaml(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        _write_gen_yaml(d, {"type": "single_module", "git": {"commit": "gen-sha"}})

        wiki_storage.save_wiki_state(d, {"last_run_commit": "new-sha", "last_run_at": "2026-01-02T00:00:00+00:00"})

        with open(os.path.join(d, "generation.yaml"), encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        assert gen["stale_update_state"]["last_run_commit"] == "new-sha"
        assert gen["type"] == "single_module"   # existing fields preserved

    def test_creates_generation_yaml_when_absent(self):
        """save_wiki_state creates generation.yaml even when none exists."""
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert not os.path.isfile(os.path.join(d, "generation.yaml"))

        wiki_storage.save_wiki_state(d, {"last_run_commit": "new-sha", "last_run_at": "2026-01-02T00:00:00+00:00"})

        gen_path = os.path.join(d, "generation.yaml")
        assert os.path.isfile(gen_path)
        with open(gen_path, encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        assert gen["stale_update_state"]["last_run_commit"] == "new-sha"

    def test_atomic_write_does_not_leave_tmp_file(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        _write_gen_yaml(d, {"type": "single_module"})

        wiki_storage.save_wiki_state(d, {"last_run_commit": "sha"})

        assert not os.path.isfile(os.path.join(d, "generation.yaml.tmp"))


# ---------------------------------------------------------------------------
# list_all_wikis — type field drives multi_module flag
# ---------------------------------------------------------------------------

class TestListAllWikis:
    def test_all_wikis_classified_as_multi_module(self):
        """After unification all wikis report multi_module=True regardless of type field."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_manifest(d, {"wiki_structure": {"pages": []}, "git": {}})
        _write_gen_yaml(d, {"type": "single_module", "git": {}})

        wikis = wiki_storage.list_all_wikis()
        match = next((w for w in wikis if w["repo"] == REPO), None)
        assert match is not None
        assert match["multi_module"] is True

    def test_multi_module_wiki_classified_correctly(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"type": "multi_module", "init": {}})

        wikis = wiki_storage.list_all_wikis()
        match = next((w for w in wikis if w["repo"] == REPO), None)
        assert match is not None
        assert match["multi_module"] is True

    def test_legacy_multi_module_wiki_no_type_field_classified_correctly(self):
        """Old multi-module wiki without type field stays multi_module."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"init": {"owner": OWNER, "repo": REPO}})

        wikis = wiki_storage.list_all_wikis()
        match = next((w for w in wikis if w["repo"] == REPO), None)
        assert match is not None
        assert match["multi_module"] is True


# ---------------------------------------------------------------------------
# _baseline_commit / _record_stale_run — use generation.yaml
# ---------------------------------------------------------------------------

class TestBaselineViaGenerationYaml:
    def test_baseline_reads_from_generation_yaml(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {
            "type": "single_module",
            "git": {"commit": "gen-sha"},
            "stale_update_state": {"last_run_commit": "run-sha"},
        })
        assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH) == "run-sha"

    def test_baseline_falls_back_to_git_commit_in_gen_yaml(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"type": "single_module", "git": {"commit": "gen-sha"}})
        assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH) == "gen-sha"

    def test_record_stale_run_writes_to_generation_yaml(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"type": "single_module", "git": {"commit": "gen-sha"}})

        _record_stale_run(REPO_TYPE, OWNER, REPO, LANG, "new-head", BRANCH)

        state = wiki_storage.load_wiki_state(d)
        assert state["last_run_commit"] == "new-head"
        assert state.get("last_run_at") is not None

    def test_record_stale_run_lazy_migrates_old_wiki(self):
        """Old single-module wiki with no generation.yaml gets one on first record."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_manifest(d, {"git": {"commit": "gen-sha"}})

        _record_stale_run(REPO_TYPE, OWNER, REPO, LANG, "new-head", BRANCH)

        assert os.path.isfile(os.path.join(d, "generation.yaml"))
        assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG, BRANCH) == "new-head"


# ---------------------------------------------------------------------------
# _save_manifest writes generation.yaml for new single-module wikis
# ---------------------------------------------------------------------------

class TestSaveManifestWritesGenYaml:
    def test_generation_yaml_written_by_save_manifest(self):
        """_save_manifest writes git info and stale defaults to generation.yaml."""
        from api.wiki_generator import WikiJob, JobStatus, _save_manifest

        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)

        job = WikiJob(
            job_id="j1",
            status=JobStatus.GENERATING_PAGES,
            owner=OWNER, repo=REPO, repo_type=REPO_TYPE, language=LANG, branch=BRANCH,
            wiki_structure={"id": REPO, "title": REPO, "pages": []},
            git_info={"commit": "abc123", "branch": "main"},
        )
        _save_manifest(job)

        d = _storage_dir()
        gen_path = os.path.join(d, "generation.yaml")
        assert os.path.isfile(gen_path), "generation.yaml not created by _save_manifest"
        with open(gen_path, encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        assert gen["git"]["commit"] == "abc123"
        assert "stale_update_state" in gen

    def test_generation_yaml_not_overwritten_if_already_exists(self):
        """Calling _save_manifest a second time should not overwrite an
        existing generation.yaml (e.g. one with stale_update_state)."""
        from api.wiki_generator import WikiJob, JobStatus, _save_manifest

        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {
            "type": "single_module",
            "git": {"commit": "abc123"},
            "stale_update_state": {"last_run_commit": "run-sha"},
        })

        job = WikiJob(
            job_id="j2",
            status=JobStatus.GENERATING_PAGES,
            owner=OWNER, repo=REPO, repo_type=REPO_TYPE, language=LANG, branch=BRANCH,
            wiki_structure={"id": REPO, "title": REPO, "pages": []},
            git_info={"commit": "abc123", "branch": "main"},
        )
        _save_manifest(job)

        with open(os.path.join(d, "generation.yaml"), encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        # stale_update_state preserved — not reset by re-generation
        assert gen["stale_update_state"]["last_run_commit"] == "run-sha"


# ---------------------------------------------------------------------------
# read_full_wiki_multi — single synthetic-root nav flattening
# ---------------------------------------------------------------------------

def _write_module_pages(storage_dir: str, mod: str, pages: dict) -> None:
    """Write pages to modules/{mod}/pages/ and a manifest listing them."""
    mod_pages = os.path.join(storage_dir, "modules", mod, "pages")
    os.makedirs(mod_pages, exist_ok=True)
    manifest_pages = []
    for page_id, content in pages.items():
        with open(os.path.join(mod_pages, f"{page_id}.md"), "w") as f:
            f.write(content)
        manifest_pages.append({"id": page_id, "title": page_id.replace("-", " ").title()})
    with open(os.path.join(storage_dir, "modules", mod, "manifest.json"), "w") as f:
        import json as _json
        _json.dump({"wiki_structure": {"id": mod, "pages": manifest_pages, "sections": [
            {"id": "sec-a", "title": "Section A", "pages": list(pages.keys())},
        ], "rootSections": ["sec-a"]}}, f)


class TestReadFullWikiMultiNavFlattening:
    def test_single_synthetic_root_hoists_subsections(self):
        """Single-module wiki: subsections of the one module become rootSections."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"init": {"owner": OWNER, "repo": REPO}})
        _write_module_pages(d, REPO, {"page-1": "# P1\n", "page-2": "# P2\n"})

        data = wiki_storage.read_full_wiki_multi(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert data is not None
        root = data["wiki_structure"]["rootSections"]
        # The module section itself should NOT be the only root; its
        # sub-section "sec-a" should be hoisted to root level.
        assert f"{REPO}__sec-a" in root

    def test_multi_module_rootsections_not_flattened(self):
        """Two-module wiki: rootSections remain as module-level IDs."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"init": {"owner": OWNER, "repo": REPO}})
        _write_module_pages(d, "alpha", {"p1": "# P1\n"})
        _write_module_pages(d, "beta", {"p2": "# P2\n"})

        data = wiki_storage.read_full_wiki_multi(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert data is not None
        root = data["wiki_structure"]["rootSections"]
        assert "alpha" in root
        assert "beta" in root

    def test_single_module_description_uses_repo_name(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"init": {"owner": OWNER, "repo": REPO}})
        _write_module_pages(d, REPO, {"p": "# P\n"})

        data = wiki_storage.read_full_wiki_multi(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert data is not None
        desc = data["wiki_structure"]["description"]
        # Single-module: description is the repo name, not "Multi-module…"
        assert "Multi-module" not in desc

    def test_multi_module_description_mentions_module_count(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"init": {"owner": OWNER, "repo": REPO}})
        _write_module_pages(d, "alpha", {"p1": "# P1\n"})
        _write_module_pages(d, "beta", {"p2": "# P2\n"})

        data = wiki_storage.read_full_wiki_multi(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert data is not None
        desc = data["wiki_structure"]["description"]
        assert "2 modules" in desc

    def test_returns_none_when_no_gen_yaml(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        data = wiki_storage.read_full_wiki_multi(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert data is None

    def test_returns_none_when_no_pages(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        d = _storage_dir()
        _write_gen_yaml(d, {"init": {"owner": OWNER, "repo": REPO}})
        data = wiki_storage.read_full_wiki_multi(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
        assert data is None


class TestRevisedMarkerReason:
    """Distinguishable revised.marker: existence semantics unchanged (so the
    resume-completeness check still works), but the file content records
    WHY it's marked — so a future TS-callgraph improvement can reprocess
    just the 'skipped:no-neighbors' pages without a force-rebuild."""

    def _marker_path(self, page_id):
        return wiki_storage.round_cache_path(
            OWNER, REPO, REPO_TYPE, LANG, page_id, "revised.marker", BRANCH
        )

    def test_default_reason_is_revised(self):
        wiki_storage.touch_revised_marker(OWNER, REPO, REPO_TYPE, LANG, "page-1", branch=BRANCH)
        assert wiki_storage.has_revised_marker(
            OWNER, REPO, REPO_TYPE, LANG, "page-1", BRANCH
        )
        with open(self._marker_path("page-1"), encoding="utf-8") as f:
            assert f.read() == "revised"

    def test_skip_reason_is_distinguishable_but_still_marked(self):
        wiki_storage.touch_revised_marker(
            OWNER, REPO, REPO_TYPE, LANG, "page-2",
            reason="skipped:no-neighbors",
            branch=BRANCH,
        )
        # Existence check unchanged → resume-completeness still passes.
        assert wiki_storage.has_revised_marker(
            OWNER, REPO, REPO_TYPE, LANG, "page-2", BRANCH
        )
        with open(self._marker_path("page-2"), encoding="utf-8") as f:
            assert f.read() == "skipped:no-neighbors"


# ---------------------------------------------------------------------------
# search_pages — must cover module page dirs, not just root pages/
# ---------------------------------------------------------------------------

class TestSearchPages:
    """search_pages walks root pages/ AND every modules/<m>/pages/ dir.

    IDs follow the read_page conventions (bare stem for root pages,
    `<module>__<stem>` for module pages) so every result is directly
    openable via the page endpoint. Synthetic modules (prelude-faq) stay
    searchable — search is part of the serving layer.
    """

    def _build_wiki(self) -> str:
        sd = _storage_dir()
        root_pages = os.path.join(sd, "pages")
        os.makedirs(root_pages, exist_ok=True)
        with open(os.path.join(root_pages, "architecture-overview.md"), "w",
                  encoding="utf-8") as f:
            f.write("# Architecture Overview\n\nRadiusService handles auth.\n")

        mod_pages = os.path.join(sd, "modules", "webservice", "pages")
        os.makedirs(mod_pages, exist_ok=True)
        with open(os.path.join(mod_pages, "page-1.md"), "w", encoding="utf-8") as f:
            f.write(
                "<details>\n<summary>Source Files</summary>\n\n"
                "- `RadiusConfig.java`\n</details>\n\n"
                "# RADIUS Config\n\n"
                "RadiusService parses configs. RadiusService validates. "
                "RadiusService persists.\n"
            )

        faq_pages = os.path.join(sd, "modules", "prelude-faq", "pages")
        os.makedirs(faq_pages, exist_ok=True)
        with open(os.path.join(faq_pages, "how-radius.md"), "w", encoding="utf-8") as f:
            f.write("# How RADIUS auth works\n\nRadiusService overview.\n")
        return sd

    def _search(self, query: str = "RadiusService"):
        return wiki_storage.search_pages(
            OWNER, REPO, REPO_TYPE, LANG, query, branch=BRANCH)

    def test_module_pages_are_searched(self):
        self._build_wiki()
        ids = {r["page_id"] for r in self._search()}
        assert "webservice__page-1" in ids
        assert "prelude-faq__how-radius" in ids

    def test_root_page_keeps_bare_id(self):
        self._build_wiki()
        ids = {r["page_id"] for r in self._search()}
        assert "architecture-overview" in ids

    def test_results_sorted_by_match_count(self):
        self._build_wiki()
        results = self._search()
        assert results[0]["page_id"] == "webservice__page-1"
        assert results[0]["match_count"] == 3

    def test_every_result_id_resolves_via_read_page(self):
        self._build_wiki()
        for r in self._search():
            content = wiki_storage.read_page(
                OWNER, REPO, REPO_TYPE, LANG, r["page_id"], BRANCH)
            assert content, f"unresolvable page_id: {r['page_id']}"

    def test_module_hits_survive_missing_root_pages_dir(self):
        sd = self._build_wiki()
        import shutil
        shutil.rmtree(os.path.join(sd, "pages"))
        ids = {r["page_id"] for r in self._search()}
        assert "webservice__page-1" in ids

    def test_title_falls_back_to_page_h1(self):
        self._build_wiki()
        by_id = {r["page_id"]: r for r in self._search()}
        assert by_id["webservice__page-1"]["title"] == "RADIUS Config"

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


def _storage_dir() -> str:
    return wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG)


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
    def test_no_generation_yaml_returns_false(self, tmp_path):
        """Legacy single-module wiki: no generation.yaml → False."""
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        assert wiki_storage.is_multi_module_storage(d) is False

    def test_type_multi_module_returns_true(self, tmp_path):
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        _write_gen_yaml(d, {"type": "multi_module"})
        assert wiki_storage.is_multi_module_storage(d) is True

    def test_type_single_module_returns_false(self, tmp_path):
        d = str(tmp_path / "wiki")
        os.makedirs(d)
        _write_gen_yaml(d, {"type": "single_module", "git": {}})
        assert wiki_storage.is_multi_module_storage(d) is False

    def test_no_type_field_returns_true(self, tmp_path):
        """Legacy multi-module wiki: generation.yaml exists but no type field → True."""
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
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        _write_gen_yaml(d, {
            "type": "single_module",
            "stale_update_state": {
                "last_run_commit": "abc123",
                "last_run_at": "2026-01-01T00:00:00+00:00",
            },
        })
        state = wiki_storage.load_wiki_state(d)
        assert state["last_run_commit"] == "abc123"

    def test_falls_back_to_manifest_json_when_no_gen_yaml(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        _write_manifest(d, {
            "git": {"commit": "gen-sha"},
            "stale_update_state": {"last_run_commit": "from-manifest"},
        })
        state = wiki_storage.load_wiki_state(d)
        assert state["last_run_commit"] == "from-manifest"

    def test_returns_empty_dict_when_no_state_recorded(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        _write_gen_yaml(d, {"type": "single_module"})
        assert wiki_storage.load_wiki_state(d) == {}

    def test_returns_empty_dict_when_nothing_exists(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        assert wiki_storage.load_wiki_state(d) == {}


# ---------------------------------------------------------------------------
# save_wiki_state
# ---------------------------------------------------------------------------

class TestSaveWikiState:
    def test_writes_to_existing_generation_yaml(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        _write_gen_yaml(d, {"type": "single_module", "git": {"commit": "gen-sha"}})

        wiki_storage.save_wiki_state(d, {"last_run_commit": "new-sha", "last_run_at": "2026-01-02T00:00:00+00:00"})

        with open(os.path.join(d, "generation.yaml"), encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        assert gen["stale_update_state"]["last_run_commit"] == "new-sha"
        assert gen["type"] == "single_module"   # existing fields preserved

    def test_lazy_migration_creates_generation_yaml_for_old_single_module_wiki(self):
        """Old wiki with only manifest.json gets generation.yaml on first save."""
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        _write_manifest(d, {"git": {"commit": "gen-sha", "branch": "main"}})
        assert not os.path.isfile(os.path.join(d, "generation.yaml"))

        wiki_storage.save_wiki_state(d, {"last_run_commit": "new-sha", "last_run_at": "2026-01-02T00:00:00+00:00"})

        gen_path = os.path.join(d, "generation.yaml")
        assert os.path.isfile(gen_path)
        with open(gen_path, encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        assert gen["type"] == "single_module"
        assert gen["git"]["commit"] == "gen-sha"    # carried over from manifest
        assert gen["stale_update_state"]["last_run_commit"] == "new-sha"

    def test_atomic_write_does_not_leave_tmp_file(self):
        d = _storage_dir()
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        _write_gen_yaml(d, {"type": "single_module"})

        wiki_storage.save_wiki_state(d, {"last_run_commit": "sha"})

        assert not os.path.isfile(os.path.join(d, "generation.yaml.tmp"))


# ---------------------------------------------------------------------------
# list_all_wikis — type field drives multi_module flag
# ---------------------------------------------------------------------------

class TestListAllWikis:
    def test_single_module_wiki_with_gen_yaml_not_classified_as_multi(self):
        """A single-module wiki that now has generation.yaml must NOT be
        classified as multi_module after the unification refactor."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_manifest(d, {"wiki_structure": {"pages": []}, "git": {}})
        _write_gen_yaml(d, {"type": "single_module", "git": {}})

        wikis = wiki_storage.list_all_wikis()
        match = next((w for w in wikis if w["repo"] == REPO), None)
        assert match is not None
        assert match["multi_module"] is False

    def test_multi_module_wiki_classified_correctly(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_gen_yaml(d, {"type": "multi_module", "init": {}})

        wikis = wiki_storage.list_all_wikis()
        match = next((w for w in wikis if w["repo"] == REPO), None)
        assert match is not None
        assert match["multi_module"] is True

    def test_legacy_multi_module_wiki_no_type_field_classified_correctly(self):
        """Old multi-module wiki without type field stays multi_module."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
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
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_gen_yaml(d, {
            "type": "single_module",
            "git": {"commit": "gen-sha"},
            "stale_update_state": {"last_run_commit": "run-sha"},
        })
        assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) == "run-sha"

    def test_baseline_falls_back_to_git_commit_in_gen_yaml(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_gen_yaml(d, {"type": "single_module", "git": {"commit": "gen-sha"}})
        assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) == "gen-sha"

    def test_record_stale_run_writes_to_generation_yaml(self):
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_gen_yaml(d, {"type": "single_module", "git": {"commit": "gen-sha"}})

        _record_stale_run(REPO_TYPE, OWNER, REPO, LANG, "new-head")

        state = wiki_storage.load_wiki_state(d)
        assert state["last_run_commit"] == "new-head"
        assert state.get("last_run_at") is not None

    def test_record_stale_run_lazy_migrates_old_wiki(self):
        """Old single-module wiki with no generation.yaml gets one on first record."""
        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_manifest(d, {"git": {"commit": "gen-sha"}})

        _record_stale_run(REPO_TYPE, OWNER, REPO, LANG, "new-head")

        assert os.path.isfile(os.path.join(d, "generation.yaml"))
        assert _baseline_commit(REPO_TYPE, OWNER, REPO, LANG) == "new-head"


# ---------------------------------------------------------------------------
# _save_manifest writes generation.yaml for new single-module wikis
# ---------------------------------------------------------------------------

class TestSaveManifestWritesGenYaml:
    def test_generation_yaml_written_for_single_module_wiki(self):
        from api.wiki_generator import WikiJob, JobStatus, _save_manifest

        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)

        job = WikiJob(
            job_id="j1",
            status=JobStatus.GENERATING_PAGES,
            owner=OWNER, repo=REPO, repo_type=REPO_TYPE, language=LANG,
            wiki_structure={"id": REPO, "title": REPO, "pages": []},
            git_info={"commit": "abc123", "branch": "main"},
        )
        _save_manifest(job)

        d = _storage_dir()
        gen_path = os.path.join(d, "generation.yaml")
        assert os.path.isfile(gen_path), "generation.yaml not created by _save_manifest"
        with open(gen_path, encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        assert gen["type"] == "single_module"
        assert gen["git"]["commit"] == "abc123"
        assert "stale_update_state" in gen

    def test_generation_yaml_not_overwritten_if_already_exists(self):
        """Calling _save_manifest a second time should not overwrite an
        existing generation.yaml (e.g. one with stale_update_state)."""
        from api.wiki_generator import WikiJob, JobStatus, _save_manifest

        wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG)
        d = _storage_dir()
        _write_gen_yaml(d, {
            "type": "single_module",
            "git": {"commit": "abc123"},
            "stale_update_state": {"last_run_commit": "run-sha"},
        })

        job = WikiJob(
            job_id="j2",
            status=JobStatus.GENERATING_PAGES,
            owner=OWNER, repo=REPO, repo_type=REPO_TYPE, language=LANG,
            wiki_structure={"id": REPO, "title": REPO, "pages": []},
            git_info={"commit": "abc123", "branch": "main"},
        )
        _save_manifest(job)

        with open(os.path.join(d, "generation.yaml"), encoding="utf-8") as f:
            gen = yaml.safe_load(f)
        # stale_update_state preserved — not reset by re-generation
        assert gen["stale_update_state"]["last_run_commit"] == "run-sha"

"""Tests for the source-file-per-page index helpers in wiki_storage.

Drives `read_page_sources` and `pages_affected_by` directly. No HTTP,
no LLM. The autouse `_isolate_env` fixture redirects
`wiki_storage.get_prelude_root` to a tmp dir, so writes go to
`tmp_path/.prelude/...`.
"""
from __future__ import annotations

import json
import os

import pytest

from api import wiki_storage


pytestmark = pytest.mark.api


REPO_TYPE = "local"
OWNER = "alice"
REPO = "myrepo"
LANG = "en"


def _write_manifest(owner, repo, repo_type, language, pages):
    """Write a manifest.json with the given pages list. Each page is a dict
    `{id, filePaths}`."""
    wiki_storage.ensure_storage_dir(owner, repo, repo_type, language, "main")
    manifest_path = wiki_storage.get_manifest_path(owner, repo, repo_type, language, "main")
    manifest = {
        "wiki_structure": {"id": repo, "title": repo, "pages": pages},
        "repo": {"owner": owner, "repo": repo, "type": repo_type},
    }
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f)


# ---------------------------------------------------------------------------
# read_page_sources — single-module
# ---------------------------------------------------------------------------

def test_read_page_sources_empty_when_no_manifest():
    assert wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main") == {}


def test_read_page_sources_returns_filePaths_per_page():
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth",  "filePaths": ["src/auth.py", "src/users.py"]},
        {"id": "db",    "filePaths": ["src/db.py"]},
    ])
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    # Root manifest.json is the repo-level (cross-module) manifest — pages get __repo__ prefix
    assert out == {
        "__repo__auth": ["src/auth.py", "src/users.py"],
        "__repo__db":   ["src/db.py"],
    }


def test_read_page_sources_handles_missing_filePaths_field():
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "intro"},  # no filePaths
        {"id": "details", "filePaths": []},  # empty list
    ])
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    assert out == {"__repo__intro": [], "__repo__details": []}


def test_read_page_sources_skips_pages_without_id():
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth", "filePaths": ["src/auth.py"]},
        {"filePaths": ["src/orphan.py"]},  # no id
    ])
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    assert out == {"__repo__auth": ["src/auth.py"]}


def test_read_page_sources_recovers_from_corrupt_manifest():
    """A malformed manifest should produce {} (logged warning), not raise."""
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    manifest_path = wiki_storage.get_manifest_path(OWNER, REPO, REPO_TYPE, LANG, "main")
    with open(manifest_path, "w", encoding="utf-8") as f:
        f.write("{not valid json")
    assert wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main") == {}


# ---------------------------------------------------------------------------
# read_page_sources — multi-module
# ---------------------------------------------------------------------------

def _write_multi_module(owner, repo, repo_type, language, modules):
    """Write a generation.yaml + per-module manifests.

    `modules` is `{module_name: [{id, filePaths}, ...]}`.
    """
    storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, language, "main")
    os.makedirs(storage_dir, exist_ok=True)
    gen_path = os.path.join(storage_dir, "generation.yaml")
    with open(gen_path, "w", encoding="utf-8") as f:
        f.write("init:\n  repo: " + repo + "\nmodules_done: " +
                str(list(modules)) + "\n")
    for mod, pages in modules.items():
        mod_dir = os.path.join(storage_dir, "modules", mod)
        os.makedirs(mod_dir, exist_ok=True)
        with open(os.path.join(mod_dir, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump({
                "wiki_structure": {"id": mod, "pages": pages},
            }, f)


def test_read_page_sources_multi_module_namespaces_ids():
    _write_multi_module(OWNER, REPO, REPO_TYPE, LANG, modules={
        "webservice": [
            {"id": "controllers", "filePaths": ["webservice/controllers/auth.py"]},
        ],
        "coordinator": [
            {"id": "scheduler", "filePaths": ["coordinator/sched.py"]},
        ],
    })
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    assert out == {
        "webservice__controllers": ["webservice/controllers/auth.py"],
        "coordinator__scheduler": ["coordinator/sched.py"],
    }


def test_read_page_sources_multi_module_includes_repo_level():
    """If a multi-module repo also has a top-level manifest.json (the
    landing page / cross-module synthesis), those pages get the
    __repo__ prefix to match the page-id convention used elsewhere."""
    _write_multi_module(OWNER, REPO, REPO_TYPE, LANG, modules={
        "webservice": [{"id": "x", "filePaths": ["webservice/x.py"]}],
    })
    # Add a repo-level manifest with a synthesis page.
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "architecture-overview", "filePaths": ["README.md"]},
    ])
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    assert out == {
        "webservice__x": ["webservice/x.py"],
        "__repo__architecture-overview": ["README.md"],
    }


def test_read_page_sources_multi_module_skips_module_without_manifest():
    """A module dir with no manifest.json is silently skipped, not an error."""
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    os.makedirs(os.path.join(storage_dir, "modules", "incomplete"), exist_ok=True)
    _write_multi_module(OWNER, REPO, REPO_TYPE, LANG, modules={
        "complete": [{"id": "x", "filePaths": ["x.py"]}],
    })
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    assert out == {"complete__x": ["x.py"]}


# ---------------------------------------------------------------------------
# pages_affected_by
# ---------------------------------------------------------------------------

def test_pages_affected_by_empty_changed_returns_empty():
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth", "filePaths": ["src/auth.py"]},
    ])
    assert wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, [], "main") == set()


def test_pages_affected_by_single_match():
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth", "filePaths": ["src/auth.py", "src/users.py"]},
        {"id": "db",   "filePaths": ["src/db.py"]},
    ])
    assert wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["src/auth.py"], "main") == {"__repo__auth"}


def test_pages_affected_by_one_file_multiple_pages():
    """A shared file (e.g. src/api.py) maps to every page that lists it."""
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth",  "filePaths": ["src/api.py", "src/auth.py"]},
        {"id": "users", "filePaths": ["src/api.py", "src/users.py"]},
    ])
    assert wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["src/api.py"], "main") == {"__repo__auth", "__repo__users"}


def test_pages_affected_by_no_match_returns_empty():
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth", "filePaths": ["src/auth.py"]},
    ])
    assert wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["other/file.py"], "main") == set()


def test_pages_affected_by_handles_set_input():
    """Accepts both list and set."""
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "auth", "filePaths": ["src/auth.py"]},
    ])
    assert wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, {"src/auth.py"}, "main") == {"__repo__auth"}


def test_pages_affected_by_multi_module():
    _write_multi_module(OWNER, REPO, REPO_TYPE, LANG, modules={
        "webservice": [{"id": "ctrl", "filePaths": ["webservice/ctrl.py"]}],
        "coordinator": [{"id": "sched", "filePaths": ["coordinator/sched.py"]}],
    })
    assert wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG,
        ["webservice/ctrl.py", "coordinator/sched.py"], "main") == {"webservice__ctrl", "coordinator__sched"}


# ---------------------------------------------------------------------------
# Path conventions
# ---------------------------------------------------------------------------

def test_read_page_sources_paths_returned_verbatim():
    """No normalisation. The manifest stores what the LLM was told;
    pages_affected_by's caller is responsible for matching the same
    relative-path convention."""
    _write_manifest(OWNER, REPO, REPO_TYPE, LANG, pages=[
        {"id": "x", "filePaths": ["./src/auth.py", "src/db.py", "src/db.py"]},
    ])
    out = wiki_storage.read_page_sources(OWNER, REPO, REPO_TYPE, LANG, "main")
    # Duplicates and ./ prefix are preserved — caller's job to canonicalise.
    assert out["__repo__x"] == ["./src/auth.py", "src/db.py", "src/db.py"]

"""QA gap-fill for `read_page_sources` / `pages_affected_by` (slice 11).

IMPL's `tests/api/test_source_file_index.py` covers single + multi-module
shape, namespacing, repo-level synthesis, corrupt-manifest recovery for
`read_page_sources`, set/list input, and intra-module fan-out. These
tests fill the boundary gaps:

- corrupt manifest at the `pages_affected_by` boundary
- cross-module file fan-out (a shared file in pages from different modules)
- exact-match contract (defends UI-Q6 default — substring/prefix don't match)
- empty manifest (pages list present but empty)
- partial multi-module (some modules' manifests corrupt; others readable)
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


def _write_manifest(pages):
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    path = wiki_storage.get_manifest_path(OWNER, REPO, REPO_TYPE, LANG, "main")
    manifest = {
        "wiki_structure": {"id": REPO, "title": REPO, "pages": pages},
        "repo": {"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f)


def _write_multi_module(modules):
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    os.makedirs(storage_dir, exist_ok=True)
    with open(os.path.join(storage_dir, "generation.yaml"),
              "w", encoding="utf-8") as f:
        f.write(f"init:\n  repo: {REPO}\n")
    for mod, pages in modules.items():
        mod_dir = os.path.join(storage_dir, "modules", mod)
        os.makedirs(mod_dir, exist_ok=True)
        with open(os.path.join(mod_dir, "manifest.json"),
                  "w", encoding="utf-8") as f:
            json.dump({"wiki_structure": {"id": mod, "pages": pages}}, f)


# ---------------------------------------------------------------------------
# pages_affected_by: corrupt manifest fails soft.
# ---------------------------------------------------------------------------

def test_pages_affected_by_corrupt_manifest_returns_empty_set():
    """If `read_page_sources` short-circuits to {} on a corrupt manifest,
    `pages_affected_by` must return an empty set rather than raising or
    leaking the JSON parse error.
    """
    wiki_storage.ensure_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    path = wiki_storage.get_manifest_path(OWNER, REPO, REPO_TYPE, LANG, "main")
    with open(path, "w", encoding="utf-8") as f:
        f.write("{not valid json")

    result = wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["src/auth.py"], "main")
    assert result == set()


# ---------------------------------------------------------------------------
# Cross-module fan-out: a shared file maps to pages in different modules.
# ---------------------------------------------------------------------------

def test_pages_affected_by_cross_module_fan_out():
    """In a monorepo, a shared utility file (e.g. a top-level `src/api.py`)
    can inform pages in multiple modules. STALE_UPDATE must regen all of
    them, not just one. The page-id namespacing must NOT prevent the
    intersection match.
    """
    _write_multi_module({
        "webservice": [
            {"id": "ctrl", "filePaths": ["src/api.py", "webservice/ctrl.py"]},
        ],
        "coordinator": [
            {"id": "sched", "filePaths": ["src/api.py", "coordinator/sched.py"]},
        ],
    })

    result = wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["src/api.py"], "main")
    assert result == {"webservice__ctrl", "coordinator__sched"}, (
        f"expected fan-out across modules; got {result}"
    )


# ---------------------------------------------------------------------------
# Exact-match contract (UI-Q6 default — not prefix, not substring).
# ---------------------------------------------------------------------------

def test_pages_affected_by_does_not_substring_match():
    """`src/auth.py.bak` is NOT `src/auth.py`. A substring/prefix match
    would falsely regen the auth page on every backup-file edit.
    """
    _write_manifest([
        {"id": "auth", "filePaths": ["src/auth.py"]},
    ])
    result = wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG,
        ["src/auth.py.bak", "src/au"], "main",  # near-misses
    )
    assert result == set()


def test_pages_affected_by_does_not_prefix_match_directories():
    """A page's `filePaths` says `src/auth.py`. A change to `src/auth/`
    (a directory rename / new subdir) is not the same file. Caller is
    responsible for any path canonicalisation.
    """
    _write_manifest([
        {"id": "auth", "filePaths": ["src/auth.py"]},
    ])
    result = wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG,
        ["src/auth/__init__.py", "src/", "src"], "main")
    assert result == set()


# ---------------------------------------------------------------------------
# Empty manifest (no pages).
# ---------------------------------------------------------------------------

def test_pages_affected_by_empty_pages_array_returns_empty():
    """Manifest exists but has no pages; pages_affected_by must return set()
    regardless of changed_files content.
    """
    _write_manifest(pages=[])
    result = wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["src/anything.py"], "main")
    assert result == set()


# ---------------------------------------------------------------------------
# Partial multi-module: one module's manifest is corrupt; others readable.
# Fail-soft per module — corrupt module yields nothing, healthy modules
# still contribute to the result.
# ---------------------------------------------------------------------------

def test_pages_affected_by_partial_multi_module_corruption():
    """If one module's manifest is broken, the helper still returns
    matches from the other (healthy) modules. STALE_UPDATE shouldn't be
    blocked by one corrupt module.
    """
    _write_multi_module({
        "webservice": [{"id": "ctrl", "filePaths": ["webservice/ctrl.py"]}],
    })
    # Corrupt a second module's manifest.
    storage_dir = wiki_storage.get_storage_dir(OWNER, REPO, REPO_TYPE, LANG, "main")
    bad_dir = os.path.join(storage_dir, "modules", "broken")
    os.makedirs(bad_dir, exist_ok=True)
    with open(os.path.join(bad_dir, "manifest.json"),
              "w", encoding="utf-8") as f:
        f.write("{not json")

    result = wiki_storage.pages_affected_by(
        OWNER, REPO, REPO_TYPE, LANG, ["webservice/ctrl.py"], "main")
    assert result == {"webservice__ctrl"}

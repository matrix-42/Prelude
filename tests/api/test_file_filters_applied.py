"""Integration: file-level filters actually CHANGE generation inputs.

Asserts the deterministic seams (file_tree, analyze_codebase packages,
collect_package_files) — NOT LLM prose. This is the regression for Bug A:
excluded_files / included_files were stored but never applied.
"""
from __future__ import annotations

import pytest

from api.wiki_analysis import (
    analyze_codebase, collect_package_files, fetch_local_repo_structure,
)
from api.wiki_file_filters import FileFilter

pytestmark = pytest.mark.integration


@pytest.fixture
def repo(tmp_path):
    """Sentinel-file fixture repo."""
    (tmp_path / "alpha" / "src").mkdir(parents=True)
    (tmp_path / "beta" / "src").mkdir(parents=True)
    files = {
        "alpha/src/AlphaController.py": "class AlphaController: pass\n",
        "alpha/src/AlphaService.py": "class AlphaService: pass\n",
        "alpha/src/AlphaSecret.py": "SECRET = 'do-not-include'\n",
        "beta/src/BetaController.py": "class BetaController: pass\n",
        "README.md": "# readme\n",
    }
    for rel, body in files.items():
        (tmp_path / rel).write_text(body)
    return str(tmp_path)


def _tree_set(repo, **kw):
    ff = FileFilter(kw.get("included_files"), kw.get("excluded_files"))
    tree, _ = fetch_local_repo_structure(repo, file_filter=ff if ff.active else None)
    return set(tree.splitlines())


def _all_analyzed(repo, **kw):
    ff = FileFilter(kw.get("included_files"), kw.get("excluded_files"))
    _, pkgs = analyze_codebase(repo, file_filter=ff if ff.active else None)
    out = set()
    for p in pkgs.values():
        out.update(p["all_files"])
    return out


def test_baseline_no_filter_sees_everything(repo):
    tree = _tree_set(repo)
    assert "alpha/src/AlphaSecret.py" in tree
    assert "beta/src/BetaController.py" in tree


def test_excluded_files_removes_from_tree_and_analysis(repo):
    tree = _tree_set(repo, excluded_files="*Secret.py")
    assert "alpha/src/AlphaSecret.py" not in tree
    assert "alpha/src/AlphaService.py" in tree  # others intact

    analyzed = _all_analyzed(repo, excluded_files="*Secret.py")
    assert "alpha/src/AlphaSecret.py" not in analyzed
    assert "alpha/src/AlphaController.py" in analyzed


def test_included_files_restricts_universe(repo):
    analyzed = _all_analyzed(repo, included_files="alpha/src/AlphaService.py")
    assert analyzed == {"alpha/src/AlphaService.py"}


def test_include_plus_exclude_precedence(repo):
    # include the alpha tree, but exclude secrets — exclude wins.
    analyzed = _all_analyzed(repo, included_files="alpha/**",
                             excluded_files="**/*Secret.py")
    assert "alpha/src/AlphaService.py" in analyzed
    assert "alpha/src/AlphaSecret.py" not in analyzed
    assert "beta/src/BetaController.py" not in analyzed  # not in include set


def test_collect_package_files_excludes_filtered_filepaths(repo):
    # The LLM-chosen filePaths "other" list must also honor the filter.
    _, pkgs = analyze_codebase(repo)  # unfiltered packages
    page_info = {"packages": [], "filePaths": [
        "alpha/src/AlphaService.py", "alpha/src/AlphaSecret.py"]}
    ff = FileFilter(included_files=None, excluded_files="*Secret.py")
    files = collect_package_files(page_info, pkgs, repo, file_filter=ff)
    others = [fp for fp, _ in files["other"]]
    assert "alpha/src/AlphaService.py" in others
    assert "alpha/src/AlphaSecret.py" not in others


def test_inactive_filter_is_noop(repo):
    # No file patterns → identical to no filter at all (no behavior change).
    assert _tree_set(repo) == _tree_set(repo, included_files="", excluded_files="")

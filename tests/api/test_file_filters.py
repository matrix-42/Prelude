"""Unit tests for the shared file-level filter helper (api/wiki_file_filters).

Locks the gitignore-like semantics: include narrows, exclude wins; basename vs
path globs; ** crossing segments; parser normalization + safety. See
docs (Bug A): excluded_files/included_files were stored but never applied.
"""
from __future__ import annotations

import pytest

from api.wiki_file_filters import FileFilter, is_allowed, parse_patterns

pytestmark = pytest.mark.unit


# --- parser -----------------------------------------------------------------

def test_parse_basics_and_dedup():
    raw = "*.py\n\n  alpha/x.py  \n*.py\n# comment\n"
    assert parse_patterns(raw) == ["*.py", "alpha/x.py"]


def test_parse_normalizes_and_drops_unsafe():
    raw = "./alpha/\nbeta\\sub\n/abs/path\n../escape\nok.py"
    # './alpha/' -> 'alpha'; 'beta\\sub' -> 'beta/sub'; absolute + .. dropped
    assert parse_patterns(raw) == ["alpha", "beta/sub", "ok.py"]


def test_parse_crlf():
    assert parse_patterns("a.py\r\nb.py\r\n") == ["a.py", "b.py"]


def test_parse_empty():
    assert parse_patterns("") == []
    assert parse_patterns(None) == []


# --- basename globs ---------------------------------------------------------

def test_basename_glob_matches_anywhere():
    assert is_allowed("alpha/src/AlphaSecret.py", [], ["*Secret.py"]) is False
    assert is_allowed("x/y/z/Secret.py", [], ["*Secret.py"]) is False
    assert is_allowed("alpha/src/Alpha.py", [], ["*Secret.py"]) is True


def test_exact_basename():
    assert is_allowed("a/b/README.md", [], ["README.md"]) is False
    assert is_allowed("README.md", [], ["README.md"]) is False


# --- path globs + ** --------------------------------------------------------

def test_path_glob_star_does_not_cross_slash():
    # 'alpha/*.py' matches direct children only.
    assert is_allowed("alpha/x.py", ["alpha/*.py"], []) is True
    assert is_allowed("alpha/sub/x.py", ["alpha/*.py"], []) is False


def test_doublestar_crosses_slash():
    assert is_allowed("alpha/sub/deep/x.py", ["alpha/**"], []) is True
    assert is_allowed("beta/x.py", ["alpha/**"], []) is False


def test_doublestar_prefix_with_basename_glob():
    assert is_allowed("alpha/src/AlphaSecret.py", [], ["**/*Secret.py"]) is False
    assert is_allowed("AlphaSecret.py", [], ["**/*Secret.py"]) is False  # **/ is optional


# --- include/exclude precedence --------------------------------------------

def test_include_narrows():
    inc = ["alpha/**"]
    assert is_allowed("alpha/x.py", inc, []) is True
    assert is_allowed("beta/x.py", inc, []) is False


def test_exclude_wins_over_include():
    assert is_allowed("alpha/src/AlphaSecret.py", ["alpha/**"], ["**/*Secret.py"]) is False
    assert is_allowed("alpha/src/Alpha.py", ["alpha/**"], ["**/*Secret.py"]) is True


def test_no_filters_allows_all():
    assert is_allowed("anything/at/all.py", [], []) is True


# --- FileFilter wrapper -----------------------------------------------------

def test_filefilter_inactive_when_empty():
    ff = FileFilter(None, None)
    assert ff.active is False
    assert ff.allowed("whatever.py") is True


def test_filefilter_active_and_predicate():
    ff = FileFilter(included_files="alpha/**", excluded_files="**/*Secret.py")
    assert ff.active is True
    assert ff.allowed("alpha/Alpha.py") is True
    assert ff.allowed("alpha/AlphaSecret.py") is False
    assert ff.allowed("beta/B.py") is False

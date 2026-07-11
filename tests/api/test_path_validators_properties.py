"""Property-based tests for git_log's untrusted-path validators.

`_safe_repo_relpath` and `citation_path` gate reporter/citation-supplied
paths before they are joined under a repo root, so their security contract
is a CONTAINMENT guarantee: whatever untrusted string comes in, any path
they return must stay inside the repo when joined + normalized (no
traversal, no absolute escape, no backslash/NUL/drive tricks).
"""
from __future__ import annotations

import os
import pytest
from hypothesis import given, settings, strategies as st

from api.git_log import _safe_repo_relpath, citation_path

pytestmark = pytest.mark.unit

settings.register_profile("path_validators", max_examples=300, deadline=None)
settings.load_profile("path_validators")
BOUNDED = settings(max_examples=300, deadline=None)

BASE = os.path.join(os.sep, "repo", "root")


def _contained(rel: str) -> bool:
    """True iff `rel` joined under BASE and normalized stays within BASE."""
    joined = os.path.normpath(os.path.join(BASE, rel))
    return joined == BASE or joined.startswith(BASE + os.sep)


# ── Totality / robustness ───────────────────────────────────────────────────

@BOUNDED
@given(st.text())
def test_safe_relpath_total(s):
    r = _safe_repo_relpath(s)
    assert r is None or isinstance(r, str)


@BOUNDED
@given(st.text())
def test_citation_total(s):
    r = citation_path(s)
    assert r is None or isinstance(r, str)


@pytest.mark.parametrize("bad", [
    None, "", "   ", ".", "..", "/", "/etc/passwd", "a\x00b", "a\\b",
    "..\\..\\x", "C:\\Windows", "c:/x", "../secret", "a/../../b",
    "a/./b", "a//b", "./a", "a/..", "foo/../..", "  /abs  ",
])
def test_known_unsafe_rejected(bad):
    assert _safe_repo_relpath(bad) is None


# ── The security invariant: a returned path never escapes the repo ──────────

@BOUNDED
@given(st.text())
def test_safe_relpath_never_escapes(s):
    r = _safe_repo_relpath(s)
    if r is not None:
        assert ".." not in r.split("/")
        assert not r.startswith("/")
        assert "\x00" not in r and "\\" not in r
        assert _contained(r)


@BOUNDED
@given(st.text())
def test_citation_never_escapes(s):
    r = citation_path(s)
    if r is not None:
        assert ".." not in r.split("/")
        assert _contained(r)


# ── Non-None results are self-consistent (idempotent) ───────────────────────

@BOUNDED
@given(st.text())
def test_safe_relpath_idempotent(s):
    r = _safe_repo_relpath(s)
    if r is not None:
        assert _safe_repo_relpath(r) == r


# ── Valid repo-relative paths pass through unchanged ────────────────────────

_seg = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_",
    min_size=1, max_size=12,
).filter(lambda s: s not in (".", "..") and s == s.strip())
safe_path = st.lists(_seg, min_size=1, max_size=5).map("/".join)


@BOUNDED
@given(safe_path)
def test_valid_paths_accepted_unchanged(p):
    assert _safe_repo_relpath(p) == p


# ── citation_path strips line locators, then applies the same safety ────────

@BOUNDED
@given(safe_path, st.integers(min_value=0, max_value=99999))
def test_citation_strips_line_locators(p, line):
    assert citation_path(f"{p}:{line}") == p
    assert citation_path(f"{p}#L{line}") == p
    assert citation_path(f"{p} (line {line})") == p


@BOUNDED
@given(safe_path)
def test_citation_bare_path_passthrough(p):
    assert citation_path(p) == p

"""Property-based tests for normalize_subfolder — the subfolder path that is
folded into a wiki's identity (scope_id). Because it gates an untrusted,
path-shaped input before it becomes part of the storage identity, its security
contract is CONTAINMENT: whatever comes in, a non-raising result is a clean
repo-relative POSIX path that cannot escape the repo. Example cases live in
test_subfolder_identity.py; these fuzz the invariants.
"""
from __future__ import annotations

import os
import unicodedata

import pytest
from hypothesis import given, settings, strategies as st

from api.job_model import normalize_subfolder

pytestmark = pytest.mark.unit

settings.register_profile("norm_subfolder", max_examples=300, deadline=None)
settings.load_profile("norm_subfolder")
BOUNDED = settings(max_examples=300, deadline=None)

BASE = os.path.join(os.sep, "repo", "root")


def _norm_or_none(s):
    """normalize_subfolder(s) or None if it (correctly) raised ValueError."""
    try:
        return normalize_subfolder(s)
    except ValueError:
        return None


# ── Totality: returns a str or raises ValueError — never anything else ──────

@BOUNDED
@given(st.text())
def test_total(s):
    try:
        r = normalize_subfolder(s)
    except ValueError:
        return
    assert isinstance(r, str)


# ── Containment: a non-raising result cannot escape the repo ────────────────

@BOUNDED
@given(st.text())
def test_result_is_clean_and_contained(s):
    r = _norm_or_none(s)
    if not r:                      # None (raised) or "" (whole repo) — nothing to escape
        return
    segs = r.split("/")
    assert all(seg not in ("", ".", "..") for seg in segs)   # no empty/./.. segments
    assert "\\" not in r                                      # backslashes normalized away
    assert not r.startswith("/")                              # never absolute
    joined = os.path.normpath(os.path.join(BASE, r))
    assert joined == BASE or joined.startswith(BASE + os.sep)  # stays inside BASE


# ── Idempotence + NFC: the canonical form is a fixed point ──────────────────

@BOUNDED
@given(st.text())
def test_idempotent(s):
    r = _norm_or_none(s)
    if r is None:
        return
    assert normalize_subfolder(r) == r


@BOUNDED
@given(st.text())
def test_output_is_nfc(s):
    r = _norm_or_none(s)
    if r is None:
        return
    assert r == unicodedata.normalize("NFC", r)


# ── Rejection of escaping / absolute / drive inputs (targeted) ──────────────

@pytest.mark.parametrize("bad", [
    "/abs", "/abs/path", "C:\\win", "c:/win", "..", "../x", "a/../b",
    "a/b/..", "/./x", "\\\\unc\\share",
])
def test_escaping_inputs_raise(bad):
    with pytest.raises(ValueError):
        normalize_subfolder(bad)


# ── Whole-repo canonical empties collapse to "" ─────────────────────────────

@pytest.mark.parametrize("empty", [None, "", ".", "/", "//", "./"])
def test_whole_repo_empties(empty):
    assert normalize_subfolder(empty) == ""


# ── Windows separators are normalized away — output is POSIX-only ───────────
@BOUNDED
@given(st.text())
def test_backslashes_become_slashes(s):
    r = _norm_or_none(s)
    if r is None:
        return
    assert "\\" not in r

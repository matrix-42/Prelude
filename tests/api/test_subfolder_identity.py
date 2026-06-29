"""P1 — subfolder identity layer (docs/SUBFOLDER_WIKI_TEST_PLAN.md G-IDENTITY).

scope_id default no-op (byte-identical to today), make_repo_key(subfolder=""),
normalization (aliases collapse, case kept, unsafe rejected), distinct keys.
Includes a GOLDEN literal regression for the whole-repo key (Codex: don't rely on
two-call equality — assert literal pre-change values).
"""
from __future__ import annotations

import pytest

from api.job_model import (
    branch_id, make_repo_key, normalize_subfolder, parse_repo_key,
    parse_repo_key_with_branch_id, scope_id, _try_split_5part,
)

pytestmark = pytest.mark.unit


# --- GOLDEN no-op regression (literal pre-change values) --------------------

def test_golden_wholerepo_key_unchanged():
    # Literal value computed from PRE-change behavior — must be reproduced.
    assert (make_repo_key("github", "fortinac", "FortiNAC", "en", "main")
            == "github__fortinac__FortiNAC__b-0d6e4079e36703eb__en")


def test_scope_id_empty_is_branch_id_verbatim():
    for b in ("main", "release/7.6", "développ"):
        assert scope_id(b, "") == branch_id(b)
        assert scope_id(b, None) == branch_id(b)
        assert scope_id(b) == branch_id(b)


def test_make_repo_key_default_arg_equals_explicit_empty():
    a = make_repo_key("github", "o", "r", "en", "main")
    b = make_repo_key("github", "o", "r", "en", "main", "")
    c = make_repo_key("github", "o", "r", "en", "main", subfolder=".")
    d = make_repo_key("github", "o", "r", "en", "main", subfolder="/")
    assert a == b == c == d  # all whole-repo aliases → identical key


# --- subfolder makes a DISTINCT identity ------------------------------------

def test_subfolder_key_is_distinct_and_well_shaped():
    whole = make_repo_key("github", "o", "FortiNAC", "en", "main")
    sub = make_repo_key("github", "o", "FortiNAC", "en", "main", "fortincm")
    assert sub != whole
    # shape unchanged → still parses as 5-part, segment is b-<hex>
    p5 = _try_split_5part(sub)
    assert p5 is not None and p5[3].startswith("b-")
    assert parse_repo_key(sub) == ("github", "o", "FortiNAC", "en")  # lang intact
    # different subfolders → different keys
    assert (make_repo_key("github", "o", "FortiNAC", "en", "main", "gui")
            != sub)
    # same subfolder, different branch → different key
    assert (make_repo_key("github", "o", "FortiNAC", "en", "7.6", "fortincm")
            != sub)


# --- normalization ----------------------------------------------------------

def test_aliases_collapse_to_same_identity():
    base = scope_id("main", "fortincm")
    for alias in ("fortincm/", "./fortincm", "fortincm//", "fortincm/./"):
        assert scope_id("main", alias) == base


def test_case_is_not_folded():
    assert scope_id("main", "Fortincm") != scope_id("main", "fortincm")


def test_nested_subfolder_distinct_from_parent():
    assert scope_id("main", "fortincm/common") != scope_id("main", "fortincm")


@pytest.mark.parametrize("bad", ["/abs", "C:/x", "C:\\x", "a/../b", "../x", ".."])
def test_unsafe_subfolder_rejected(bad):
    with pytest.raises(ValueError):
        normalize_subfolder(bad)


def test_normalize_examples():
    assert normalize_subfolder("") == ""
    assert normalize_subfolder(None) == ""
    assert normalize_subfolder(".") == ""
    assert normalize_subfolder("/") == ""  # all-separators → whole repo
    assert normalize_subfolder("./fortincm/") == "fortincm"
    assert normalize_subfolder("a\\b\\c") == "a/b/c"
    assert normalize_subfolder("a//b") == "a/b"

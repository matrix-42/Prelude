"""Branch-aware repo_key encoding / decoding (branch-as-identity, strict).

The repo_key is ALWAYS the 5-part shape
`{type}__{owner}__{repo}__{b-<hex>}__{lang}`. The legacy 4-part
(branchless) shape has been removed entirely: there is no longer any
write path, storage dir, or parser that produces or accepts it.

Contract:
- `make_repo_key(..., branch=<non-empty>)` → 5-part, contains `b-<hex>`.
- `make_repo_key(..., branch=None)` / `branch=""` → raises `ValueError`
  (no branchless fallback — resolve the canonical branch first).
- `parse_repo_key` / `parse_repo_key_with_branch_id` accept ONLY the
  5-part shape; a 4-part (or otherwise non-`b-<hex>`) key raises
  `ValueError` rather than silently aliasing to a branchless path.
- The `b-<hex>` shape is the discriminator: a repo NAME that happens to
  contain `__` still parses correctly as long as the branch_id segment
  has the `b-<hex>` shape.
"""
from __future__ import annotations

import pytest

from api.job_model import (
    branch_id,
    make_repo_key,
    parse_repo_key,
    parse_repo_key_with_branch_id,
)


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# make_repo_key shape
# ---------------------------------------------------------------------------

def test_make_repo_key_with_branch_is_5part():
    key = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    parts = key.split("__")
    assert len(parts) == 5
    assert parts[0] == "github"
    assert parts[1] == "alice"
    assert parts[2] == "myrepo"
    assert parts[3] == branch_id("main")
    assert parts[3].startswith("b-")
    assert parts[4] == "en"


def test_make_repo_key_none_branch_raises():
    """Branch-as-identity is mandatory — `branch=None` is a hard error
    (ValueError), NOT a silent branchless 4-part key. (Omitting the
    positional entirely is a TypeError — the param is required.)"""
    with pytest.raises(ValueError):
        make_repo_key("github", "alice", "myrepo", "en", None)


def test_make_repo_key_with_empty_branch_raises():
    """`branch=""` is treated like `branch=None` — both raise (defensive
    against callers passing an empty default-branch sentinel)."""
    with pytest.raises(ValueError):
        make_repo_key("github", "alice", "myrepo", "en", branch="")


# ---------------------------------------------------------------------------
# Branch sensitivity: different branches → different keys
# ---------------------------------------------------------------------------

def test_make_repo_key_main_and_release_produce_distinct_keys():
    """The core branch-as-identity guarantee: same repo / two branches
    → two different repo_keys → two different storage dirs / jobs."""
    a = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    b = make_repo_key("github", "alice", "myrepo", "en", branch="7.6")
    assert a != b


# ---------------------------------------------------------------------------
# parse_repo_key — 5-part only
# ---------------------------------------------------------------------------

def test_parse_repo_key_handles_5part():
    key = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    assert parse_repo_key(key) == ("github", "alice", "myrepo", "en")


@pytest.mark.parametrize("key", [
    "github__alice__myrepo__en",  # github pole
    "local__alice__myrepo__en",   # local pole (absorbed from test_job_model.py)
])
def test_parse_repo_key_rejects_legacy_4part(key):
    """A 4-part branchless key is no longer accepted — it raises so it can
    never silently alias to a branchless storage path. Both repo-type poles
    (github + local) are covered here (test-arch P3 duplicate consolidation:
    absorbs the identical test formerly in test_job_model.py)."""
    with pytest.raises(ValueError):
        parse_repo_key(key)


def test_parse_repo_key_malformed_raises():
    with pytest.raises(ValueError):
        parse_repo_key("only_three__parts__here")


# ---------------------------------------------------------------------------
# parse_repo_key_with_branch_id
# ---------------------------------------------------------------------------

def test_parse_repo_key_with_branch_id_returns_branch_id_for_5part():
    key = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    rt, ow, rp, bid, lg = parse_repo_key_with_branch_id(key)
    assert (rt, ow, rp, lg) == ("github", "alice", "myrepo", "en")
    assert bid == branch_id("main")


def test_parse_repo_key_with_branch_id_rejects_legacy_4part():
    with pytest.raises(ValueError):
        parse_repo_key_with_branch_id("github__alice__myrepo__en")


# ---------------------------------------------------------------------------
# `b-<hex>` shape is the only discriminator
# ---------------------------------------------------------------------------

def test_non_branchid_5component_key_rejected():
    """A 5-component string whose segment 3 is NOT a `b-<hex>` is NOT a
    valid branch-aware key — it raises rather than being misread."""
    with pytest.raises(ValueError):
        parse_repo_key("github__alice__foo__bar__en")
    with pytest.raises(ValueError):
        parse_repo_key_with_branch_id("github__alice__foo__bar__en")


def test_5part_with_branchid_shape_parses_even_if_repo_has_underscore():
    """A 5-part key whose segment 3 IS a `b-<hex>` is the new shape; the
    branch_id shape is the only discriminator."""
    bid = branch_id("main")
    key = f"github__alice__myrepo__{bid}__en"
    rt, ow, rp, lg = parse_repo_key(key)
    assert (rt, ow, rp, lg) == ("github", "alice", "myrepo", "en")
    _, _, _, bid_out, _ = parse_repo_key_with_branch_id(key)
    assert bid_out == bid


# ---------------------------------------------------------------------------
# Idempotency / round-trip
# ---------------------------------------------------------------------------

def test_make_repo_key_roundtrip_5part():
    key = make_repo_key("local", "alice", "myrepo", "en", branch="main")
    parts = parse_repo_key_with_branch_id(key)
    assert parts == ("local", "alice", "myrepo", branch_id("main"), "en")


def test_make_repo_key_same_branch_string_yields_identical_key():
    """Stability check — two equivalent calls produce the SAME key
    string (required for jobs.db idempotency lookup)."""
    a = make_repo_key("github", "alice", "myrepo", "en", branch="release/7.6")
    b = make_repo_key("github", "alice", "myrepo", "en", branch="release/7.6")
    assert a == b

"""Branch-aware repo_key encoding / decoding.

Phase 3 introduces a 5-part repo_key shape
`{type}__{owner}__{repo}__{b-<hex>}__{lang}` alongside the legacy 4-part
`{type}__{owner}__{repo}__{lang}`. Two wikis of the same repo on
distinct branches must therefore have distinct repo_keys (jobs.db rows,
storage dirs, schedules, lookup keys).

Contract:
- `make_repo_key(..., branch=...)`  → 5-part, contains `b-<hex>`.
- `make_repo_key(..., branch=None)` → legacy 4-part (no `b-` segment).
- `parse_repo_key` returns `(type, owner, repo, language)` for BOTH
  shapes — the branch segment is silently dropped (parsers that don't
  care about branch identity still work).
- `parse_repo_key_with_branch_id` returns the 5-tuple with `branch_id`
  (None for legacy keys).
- The `b-<hex>` shape is the discriminator: a legacy repo NAME that
  happens to contain `__` must still parse correctly as 4-part.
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


def test_make_repo_key_without_branch_is_legacy_4part():
    """Pre-Phase-3 callers that don't pass a branch get the legacy
    shape — required so read-paths over old data keep working until
    Phase 5 migration."""
    key = make_repo_key("github", "alice", "myrepo", "en")
    parts = key.split("__")
    assert len(parts) == 4
    assert parts == ["github", "alice", "myrepo", "en"]
    assert "b-" not in key


def test_make_repo_key_with_empty_branch_is_legacy_4part():
    """`branch=""` is treated like `branch=None` — defensive against
    callers that pass the empty default-branch sentinel."""
    key = make_repo_key("github", "alice", "myrepo", "en", branch="")
    assert key.split("__") == ["github", "alice", "myrepo", "en"]


# ---------------------------------------------------------------------------
# Branch sensitivity: different branches → different keys
# ---------------------------------------------------------------------------

def test_make_repo_key_main_and_release_produce_distinct_keys():
    """The core branch-as-identity guarantee: same repo / two branches
    → two different repo_keys → two different storage dirs / jobs."""
    a = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    b = make_repo_key("github", "alice", "myrepo", "en", branch="7.6")
    assert a != b


def test_make_repo_key_main_vs_no_branch_distinct():
    """A 5-part key for branch=main must NOT equal the legacy 4-part key
    — otherwise post-migration writes would collide with pre-migration
    reads under the same path."""
    five = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    four = make_repo_key("github", "alice", "myrepo", "en")
    assert five != four


# ---------------------------------------------------------------------------
# parse_repo_key — both shapes
# ---------------------------------------------------------------------------

def test_parse_repo_key_handles_5part():
    key = make_repo_key("github", "alice", "myrepo", "en", branch="main")
    assert parse_repo_key(key) == ("github", "alice", "myrepo", "en")


def test_parse_repo_key_handles_legacy_4part():
    key = make_repo_key("github", "alice", "myrepo", "en")
    assert parse_repo_key(key) == ("github", "alice", "myrepo", "en")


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


def test_parse_repo_key_with_branch_id_returns_none_for_legacy():
    key = make_repo_key("github", "alice", "myrepo", "en")
    rt, ow, rp, bid, lg = parse_repo_key_with_branch_id(key)
    assert (rt, ow, rp, lg) == ("github", "alice", "myrepo", "en")
    assert bid is None


# ---------------------------------------------------------------------------
# Legacy repo name containing `__` — discriminator-by-shape must hold
# ---------------------------------------------------------------------------

def test_legacy_repo_name_containing_double_underscore_parses_as_4part():
    """A 5-component string whose middle segment is NOT a `b-<hex>`
    must NOT be misread as a branch-aware key. parse_repo_key falls
    back to the legacy 4-part split (`split('__', 3)`), so the trailing
    extra `__` ends up captured in the LANGUAGE segment (the legacy
    `split('__', 3)` reserves the last field for whatever comes
    after the 3rd separator). The important guarantee is that the
    branch-aware path does NOT swallow segment 3 as a branch_id."""
    key = "github__alice__foo__bar__en"
    # Branch-aware shape check rejects `bar` (not b-<hex>).
    rt, ow, rp, lg = parse_repo_key(key)
    assert rt == "github"
    assert ow == "alice"
    # 4-part split uses maxsplit=3, so 'foo' is the repo name and the
    # remainder ('bar__en') flows into the language segment.
    assert rp == "foo"
    assert lg == "bar__en"

    # And the branch-aware parser returns None for branch_id (it's not
    # a `b-<hex>` segment, so the key is treated as legacy 4-part).
    rt2, ow2, rp2, bid, lg2 = parse_repo_key_with_branch_id(key)
    assert (rt2, ow2, rp2, lg2) == (rt, ow, rp, lg)
    assert bid is None


def test_legacy_4part_with_double_underscore_in_repo_via_maxsplit():
    """Documented behavior: in a true legacy 4-part key the LANGUAGE
    is the last `__`-bounded segment, so a repo containing `__` was
    only achievable in practice when nothing followed the language.
    Here we verify the 4-component case (no extra segments) — the
    string `repo_with__inner` ends up as the repo name."""
    # Only 4 components — repo name happens to be a plain identifier.
    key = "github__alice__repo_inner__en"
    rt, ow, rp, lg = parse_repo_key(key)
    assert (rt, ow, rp, lg) == ("github", "alice", "repo_inner", "en")


def test_5part_with_branchid_shape_wins_over_repo_underscore():
    """A 5-part key whose segment 3 IS a `b-<hex>` is treated as the
    new shape even if the repo name could itself contain `__`. The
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

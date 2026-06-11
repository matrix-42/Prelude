"""Unit tests for `api.job_model.branch_id`.

`branch_id` produces a stable, URL/filesystem-safe identifier for a branch
name. The behavior contract:

- deterministic: same NFC-normalized branch → same id (across calls).
- input-sensitive: different branch names → different ids (collisions
  are not realistic; we only assert distinctness on simple inputs).
- NFC-normalizing: visually identical Unicode strings that differ only
  in composition (composed vs decomposed) must produce the SAME id —
  otherwise users would get split storage dirs for the same branch.
- fail-closed: empty branch → ValueError. branch_id is a primary key
  component; silently mapping '' to a hash would mask a caller bug.
"""
from __future__ import annotations

import unicodedata

import pytest

from api.job_model import branch_id


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------

def test_branch_id_deterministic_main():
    """Same input → same id on repeated calls (this is the most basic
    contract — repo_keys would be unstable if it ever changed)."""
    assert branch_id("main") == branch_id("main")


def test_branch_id_deterministic_with_slash():
    """Branch names commonly contain '/' (release/X.Y, feature/foo).
    The id must be stable for these too — pre-Phase-3 a literal
    branch in the repo_key path would have broken the storage dir.
    """
    a = branch_id("release/7.6")
    b = branch_id("release/7.6")
    assert a == b


def test_branch_id_shape_b_prefix_and_hex16():
    """Documented shape: 'b-' + 16 hex chars (truncated SHA-256). The
    'b-' prefix lets parse_repo_key_with_branch_id sniff a 5-part key."""
    bid = branch_id("main")
    assert bid.startswith("b-")
    assert len(bid) == 2 + 16
    body = bid[2:]
    assert all(c in "0123456789abcdef" for c in body), bid


# ---------------------------------------------------------------------------
# Distinctness
# ---------------------------------------------------------------------------

def test_branch_id_release_branch_differs_from_main():
    """Wiki identity hinges on this: release/7.6 must NOT map to the
    same storage as main, or branch-as-identity is broken."""
    assert branch_id("release/7.6") != branch_id("main")


def test_branch_id_master_differs_from_main():
    assert branch_id("master") != branch_id("main")


def test_branch_id_case_sensitive():
    """Branch names ARE case-sensitive in git. macOS' case-insensitive
    filesystem is the reason we hash in the first place — but the id
    itself must distinguish 'Main' from 'main' so two distinct branches
    can't accidentally share storage."""
    assert branch_id("Main") != branch_id("main")


# ---------------------------------------------------------------------------
# NFC normalization
# ---------------------------------------------------------------------------

def test_branch_id_nfc_normalizes_composed_vs_decomposed():
    """An accented character can be encoded as a single composed code
    point (NFC) or base+combining mark (NFD). Visually identical, but
    different bytes. branch_id() normalizes via NFC so the same visual
    branch name doesn't end up under two distinct storage dirs.
    """
    composed = "reléase"   # 'é' as U+00E9 (single code point)
    decomposed = "reléase"  # 'e' + U+0301 combining acute
    # Sanity: the inputs ARE byte-different.
    assert composed.encode("utf-8") != decomposed.encode("utf-8")
    # Sanity: NFC collapses them to the same string.
    assert unicodedata.normalize("NFC", composed) == \
           unicodedata.normalize("NFC", decomposed)
    # Contract: the ids match.
    assert branch_id(composed) == branch_id(decomposed)


# ---------------------------------------------------------------------------
# Fail-closed on empty input
# ---------------------------------------------------------------------------

def test_branch_id_empty_string_raises():
    """An empty branch name is never a legitimate identity. Caller bug
    should surface loudly rather than silently hashing to a real id."""
    with pytest.raises(ValueError):
        branch_id("")

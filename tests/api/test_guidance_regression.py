"""Guidance regression suite (danger zone D7, docs/TOKEN_EXPIRY_DESIGN.md).

The token-expiry feature added UI next to the guidance editor in
GenerationModal. These tests PIN the current guidance semantics of
api/wiki_guidance.py so future UI/backend changes cannot silently break:

1. resolve_guidance precedence — UI override wins only when it has
   non-whitespace content; ''/whitespace/None all fall back to the stored
   file; nothing stored -> ''.
2. Branch-aware identity path — write_guidance_file(..., branch=...) and
   resolve_guidance(..., branch=...) round-trip through the identity-keyed
   file (distinct from the legacy repo-level file).
3. append_guidance — empty-ish guidance is a byte-identical no-op on the
   prompt; non-empty guidance appends the "Repository-specific guidance"
   section containing the guidance text.

The autouse `_isolate_env` fixture (tests/api/conftest.py) redirects
wiki_guidance.guidance_root() to a tmp dir, so these tests never touch the
real ~/.prelude/guidance.
"""
from __future__ import annotations

import pytest

from api import wiki_guidance
from api.wiki_guidance import (
    append_guidance,
    guidance_file_path,
    read_guidance_file,
    resolve_guidance,
    write_guidance_file,
)

pytestmark = pytest.mark.unit


REPO = ("github", "alice", "myrepo")  # (repo_type, owner, repo)
STORED_TEXT = "Stored guidance: focus on the billing module."
CUSTOM_TEXT = "One-run override: emphasize the auth flows."


def _write_legacy(text: str = STORED_TEXT):
    """Store guidance at the LEGACY repo-level path (no branch)."""
    return write_guidance_file(*REPO, text)


# ---------------------------------------------------------------------------
# 1. resolve_guidance precedence
# ---------------------------------------------------------------------------

def test_isolation_sanity_guidance_root_is_redirected(tmp_path):
    """Guard: conftest must have redirected guidance_root away from ~/.prelude."""
    root = wiki_guidance.guidance_root()
    assert str(root).startswith(str(tmp_path)), (
        f"guidance_root() = {root} is not under the test tmp dir; "
        "tests would touch the real ~/.prelude/guidance"
    )


def test_nonempty_custom_guidance_wins_over_stored_file():
    _write_legacy()
    result = resolve_guidance(CUSTOM_TEXT, *REPO)
    # The override is returned VERBATIM (not stripped, not merged with stored).
    assert result == CUSTOM_TEXT
    assert STORED_TEXT not in result


def test_empty_string_custom_guidance_falls_back_to_stored_file():
    _write_legacy()
    assert resolve_guidance("", *REPO) == STORED_TEXT


def test_whitespace_only_custom_guidance_falls_back_to_stored_file():
    _write_legacy()
    assert resolve_guidance("   \n\t  ", *REPO) == STORED_TEXT


def test_none_custom_guidance_falls_back_to_stored_file():
    _write_legacy()
    assert resolve_guidance(None, *REPO) == STORED_TEXT


def test_no_stored_file_and_no_custom_returns_empty_string():
    # Nothing written for this identity at all.
    assert resolve_guidance(None, *REPO) == ""
    assert resolve_guidance("", *REPO) == ""
    assert resolve_guidance("  ", *REPO) == ""


def test_nonempty_custom_guidance_wins_even_with_no_stored_file():
    assert resolve_guidance(CUSTOM_TEXT, *REPO) == CUSTOM_TEXT


def test_missing_repo_identity_returns_empty_unless_custom_given():
    # repo_type/owner/repo falsy -> stored lookup is skipped entirely.
    assert resolve_guidance(None, None, None, None) == ""
    assert resolve_guidance(CUSTOM_TEXT, None, None, None) == CUSTOM_TEXT


# ---------------------------------------------------------------------------
# 2. Branch-aware identity path round-trip
# ---------------------------------------------------------------------------

BRANCH = "release/7.6"
BRANCH_TEXT = "Branch-scoped guidance for release/7.6."


def test_branch_write_then_resolve_round_trips():
    written_path = write_guidance_file(*REPO, BRANCH_TEXT, branch=BRANCH)
    assert written_path.is_file()
    assert resolve_guidance(None, *REPO, branch=BRANCH) == BRANCH_TEXT


def test_branch_identity_path_is_scope_keyed_and_distinct_from_legacy():
    from api.job_model import scope_id

    identity_path = guidance_file_path(*REPO, branch=BRANCH)
    legacy_path = guidance_file_path(*REPO)
    assert identity_path != legacy_path
    # Identity file name embeds the scope_id (branch hash), legacy does not.
    assert scope_id(BRANCH, "") in identity_path.name
    assert legacy_path.name == "github__alice__myrepo.md"


def test_identity_file_shadows_legacy_file_when_both_exist():
    _write_legacy("legacy text")
    write_guidance_file(*REPO, BRANCH_TEXT, branch=BRANCH)
    assert resolve_guidance(None, *REPO, branch=BRANCH) == BRANCH_TEXT
    # Un-threaded (branch=None) callers still read the legacy file verbatim.
    assert resolve_guidance(None, *REPO) == "legacy text"


def test_whole_repo_branch_read_falls_back_to_legacy_when_no_identity_file():
    """Lazy-migration pin: branch given + no identity file + whole-repo wiki
    -> the legacy repo-level file still resolves."""
    _write_legacy("legacy text")
    assert resolve_guidance(None, *REPO, branch=BRANCH) == "legacy text"
    assert read_guidance_file(*REPO, branch=BRANCH) == "legacy text"


def test_custom_guidance_still_wins_over_branch_identity_file():
    write_guidance_file(*REPO, BRANCH_TEXT, branch=BRANCH)
    assert resolve_guidance(CUSTOM_TEXT, *REPO, branch=BRANCH) == CUSTOM_TEXT


# ---------------------------------------------------------------------------
# 3. append_guidance
# ---------------------------------------------------------------------------

PROMPT = "## Task\n\nGenerate the architecture overview page.\n"
HEADING = "## Repository-specific guidance"


def test_append_guidance_none_is_byte_identical_noop():
    assert append_guidance(PROMPT, None) == PROMPT


def test_append_guidance_empty_string_is_byte_identical_noop():
    assert append_guidance(PROMPT, "") == PROMPT


def test_append_guidance_whitespace_only_is_byte_identical_noop():
    assert append_guidance(PROMPT, "   \n\t \n") == PROMPT


def test_append_guidance_nonempty_appends_heading_and_text():
    guidance = "Always mention the plugin registry."
    result = append_guidance(PROMPT, guidance)
    assert result != PROMPT
    assert PROMPT in result            # original prompt kept intact
    assert result.startswith(PROMPT)   # guidance is a TRAILING section
    assert HEADING in result
    assert guidance in result
    # The heading comes after the prompt body.
    assert result.index(HEADING) > len(PROMPT) - 1


def test_append_guidance_strips_guidance_edges_but_keeps_body():
    result = append_guidance(PROMPT, "\n\n  core hint  \n\n")
    assert "core hint" in result
    assert HEADING in result

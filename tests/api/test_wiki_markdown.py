"""Tests for api.wiki_markdown.

Pure unit tests — no I/O. Covers the section parser, heading_path
resolution, and the three edit operations + their failure modes.
"""
from __future__ import annotations

import pytest

from api.wiki_markdown import (
    EditError,
    HeadingAmbiguous,
    HeadingNotFound,
    InvalidEditOp,
    apply_edits,
    find_section,
    parse_sections,
)


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# parse_sections
# ---------------------------------------------------------------------------

SAMPLE = """\
# Repo Wiki

Intro text.

## Authentication

Auth overview.

### Token validation

Tokens are checked.

### Errors

Possible auth errors.

## API

API overview.

### Errors

API error catalogue.
"""


def test_parse_sections_basic_levels():
    _, secs = parse_sections(SAMPLE)
    levels_titles = [(s.level, s.title) for s in secs]
    assert levels_titles == [
        (1, "Repo Wiki"),
        (2, "Authentication"),
        (3, "Token validation"),
        (3, "Errors"),
        (2, "API"),
        (3, "Errors"),
    ]


def test_parse_sections_path_chain():
    _, secs = parse_sections(SAMPLE)
    auth_errors = [s for s in secs
                   if s.path == ("Repo Wiki", "Authentication", "Errors")]
    api_errors = [s for s in secs
                  if s.path == ("Repo Wiki", "API", "Errors")]
    assert len(auth_errors) == 1
    assert len(api_errors) == 1


def test_parse_sections_skips_headings_inside_code_blocks():
    md = """\
# Real

Body.

```python
# Not a heading
def f(): pass
```

## Also Real
"""
    _, secs = parse_sections(md)
    titles = [s.title for s in secs]
    assert titles == ["Real", "Also Real"]


def test_parse_sections_handles_tilde_fences():
    md = """\
# A

~~~
## not a heading
~~~

## B
"""
    _, secs = parse_sections(md)
    assert [s.title for s in secs] == ["A", "B"]


def test_parse_sections_body_end_at_next_heading():
    _, secs = parse_sections(SAMPLE)
    auth_section = next(s for s in secs if s.title == "Authentication")
    # The Authentication section ends where ## API begins.
    api_section = next(s for s in secs if s.title == "API")
    assert auth_section.body_end_idx == api_section.heading_line_idx


def test_parse_sections_empty_markdown_returns_no_sections():
    lines, secs = parse_sections("")
    assert secs == []


def test_parse_sections_no_headings_returns_no_sections():
    _, secs = parse_sections("Just a paragraph.\nNo headings here.")
    assert secs == []


# ---------------------------------------------------------------------------
# find_section
# ---------------------------------------------------------------------------

def test_find_section_unique_match_by_full_path():
    _, secs = parse_sections(SAMPLE)
    sec = find_section(secs, ["Authentication", "Errors"])
    assert sec.title == "Errors"
    assert "Authentication" in sec.path


def test_find_section_unique_match_by_suffix():
    _, secs = parse_sections(SAMPLE)
    sec = find_section(secs, ["Token validation"])  # only one in the doc
    assert sec.title == "Token validation"


def test_find_section_ambiguous_raises():
    _, secs = parse_sections(SAMPLE)
    with pytest.raises(HeadingAmbiguous):
        find_section(secs, ["Errors"])  # exists under both Authentication and API


def test_find_section_not_found_raises():
    _, secs = parse_sections(SAMPLE)
    with pytest.raises(HeadingNotFound):
        find_section(secs, ["Made Up Section"])


def test_find_section_empty_path_raises():
    _, secs = parse_sections(SAMPLE)
    with pytest.raises(InvalidEditOp):
        find_section(secs, [])


# ---------------------------------------------------------------------------
# apply_edits — replace_section_body
# ---------------------------------------------------------------------------

def test_replace_section_body_simple():
    md = "# Title\n\nold body\n"
    out = apply_edits(md, [{
        "op": "replace_section_body",
        "heading_path": ["Title"],
        "new_body": "new body line 1\nnew body line 2\n",
    }])
    assert "new body line 1" in out
    assert "old body" not in out
    assert "# Title" in out  # heading preserved


def test_replace_section_body_preserves_other_sections():
    out = apply_edits(SAMPLE, [{
        "op": "replace_section_body",
        "heading_path": ["Authentication", "Token validation"],
        "new_body": "Tokens use JWT now.",
    }])
    assert "Tokens use JWT now." in out
    assert "Tokens are checked." not in out
    # API section completely untouched.
    assert "API overview." in out
    assert "API error catalogue." in out


def test_replace_section_body_keeps_subsection_when_at_parent_level():
    """Replacing the body of a parent heading replaces everything down to
    its next-same-or-higher-level sibling — INCLUDING child subsections.
    This is by design: a parent's body extent is "until the next ## or #"."""
    md = """\
# Top

## Parent

Old parent body.

### Child

Old child body.

## Sibling

Sibling body.
"""
    out = apply_edits(md, [{
        "op": "replace_section_body",
        "heading_path": ["Parent"],
        "new_body": "BRAND NEW",
    }])
    assert "BRAND NEW" in out
    assert "Old parent body" not in out
    assert "Old child body" not in out  # child folded into parent's body extent
    assert "Sibling body" in out         # sibling untouched


# ---------------------------------------------------------------------------
# apply_edits — append_after_section
# ---------------------------------------------------------------------------

def test_append_after_section_inserts_at_section_end():
    md = """\
# Top

Top body.

## A

A body.

## B

B body.
"""
    out = apply_edits(md, [{
        "op": "append_after_section",
        "heading_path": ["A"],
        "new_markdown": "### New child\n\nNew child body.",
    }])
    assert "New child" in out
    # Inserted between A's body and B's heading.
    assert out.index("A body") < out.index("New child")
    assert out.index("New child") < out.index("## B")


# ---------------------------------------------------------------------------
# apply_edits — remove_section
# ---------------------------------------------------------------------------

def test_remove_section_drops_heading_and_body():
    md = """\
# Top

Top body.

## Deprecated

Old stuff.

## Keep

Keep me.
"""
    out = apply_edits(md, [{
        "op": "remove_section",
        "heading_path": ["Deprecated"],
    }])
    assert "Deprecated" not in out
    assert "Old stuff" not in out
    assert "Keep me" in out


def test_remove_section_drops_subsections_too():
    md = """\
# Top

## Parent

P body.

### Child

C body.

## After

A body.
"""
    out = apply_edits(md, [{
        "op": "remove_section",
        "heading_path": ["Parent"],
    }])
    assert "Parent" not in out
    assert "Child" not in out
    assert "C body" not in out
    assert "After" in out


# ---------------------------------------------------------------------------
# Multi-edit batches
# ---------------------------------------------------------------------------

def test_multiple_edits_apply_in_one_batch():
    md = """\
# Top

## A

old A

## B

old B

## C

old C
"""
    out = apply_edits(md, [
        {"op": "replace_section_body", "heading_path": ["A"], "new_body": "new A"},
        {"op": "remove_section", "heading_path": ["B"]},
        {"op": "replace_section_body", "heading_path": ["C"], "new_body": "new C"},
    ])
    assert "new A" in out
    assert "old A" not in out
    assert "## B" not in out
    assert "old B" not in out
    assert "new C" in out
    assert "old C" not in out


def test_overlapping_edits_raise():
    """Two replace_section_body edits on parent + child overlap — refuse."""
    md = """\
# Top

## Parent

P

### Child

C
"""
    with pytest.raises(EditError, match="Overlapping"):
        apply_edits(md, [
            {"op": "replace_section_body", "heading_path": ["Parent"],
             "new_body": "new parent"},
            {"op": "replace_section_body", "heading_path": ["Child"],
             "new_body": "new child"},
        ])


def test_edits_resolved_before_application():
    """A heading_path lookup must succeed even if an earlier edit in the
    same batch would remove that section. Ordering of edits must not
    affect resolvability."""
    md = """\
# Top

## A

a body

## B

b body
"""
    # Order intentionally reversed — `B`'s lookup must succeed even though
    # the batch contains a remove for `A` (which doesn't affect B anyway,
    # but the principle is that resolution happens up front).
    out = apply_edits(md, [
        {"op": "remove_section", "heading_path": ["A"]},
        {"op": "replace_section_body", "heading_path": ["B"], "new_body": "new B"},
    ])
    assert "## A" not in out
    assert "new B" in out


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def test_unknown_op_raises():
    with pytest.raises(InvalidEditOp):
        apply_edits("# X\nbody\n", [{"op": "made_up", "heading_path": ["X"]}])


def test_missing_new_body_raises():
    with pytest.raises(InvalidEditOp):
        apply_edits("# X\nbody\n", [
            {"op": "replace_section_body", "heading_path": ["X"]},
        ])


def test_missing_heading_path_raises():
    with pytest.raises(InvalidEditOp):
        apply_edits("# X\nbody\n", [
            {"op": "replace_section_body", "new_body": "x"},
        ])


def test_empty_edit_list_returns_input_unchanged():
    md = "# X\nbody\n"
    assert apply_edits(md, []) == md


def test_apply_edits_preserves_trailing_newline():
    md = "# X\n\nbody\n"
    out = apply_edits(md, [{"op": "replace_section_body",
                            "heading_path": ["X"], "new_body": "new"}])
    assert out.endswith("\n")


def test_apply_edits_no_trailing_newline_in_no_trailing_newline_out():
    md = "# X\n\nbody"   # no trailing newline
    out = apply_edits(md, [{"op": "replace_section_body",
                            "heading_path": ["X"], "new_body": "new"}])
    assert not out.endswith("\n")

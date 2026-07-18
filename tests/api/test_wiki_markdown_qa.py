"""QA boundary tests for `api.wiki_markdown` (slice 12a).

IMPL ships 27 tests in `tests/api/test_wiki_markdown.py` covering parse
correctness, code-fence skipping, find_section, all three edit ops,
multi-edit batches, overlap rejection, trailing-newline preservation.

These tests fill IMPL-suggested high-value boundary gaps:
- Round-trip stability: `apply_edits(md, [])` must be byte-identical
  (not just semantically equivalent — the bridge writes back to disk).
- HTML blocks: `<div># Not a heading</div>` should not break section parsing.
- Deeply nested heading_path: 5+ levels still resolves correctly.
"""
from __future__ import annotations

import pytest

from api.wiki_markdown import apply_edits, parse_sections, find_section


pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Round-trip stability — zero edits → byte-identical (incl. trailing newline).
# ---------------------------------------------------------------------------

def test_apply_edits_empty_batch_returns_input_byte_for_byte():
    """A no-op edit batch must not perturb the markdown — not by a single
    newline. STALE_UPDATE may run repeatedly without changes; if the empty
    case rewrote files, every poll would dirty the on-disk content.
    """
    inputs = [
        "",
        "no headings, just text\n",
        "no headings, no trailing newline",
        "# Title\n\nbody\n",
        "# Title\n\nbody",  # no trailing newline
        "# A\n\nx\n\n## B\n\ny\n",
        # CRLF and mixed line endings — preserve verbatim.
        "# A\r\n\r\nx\r\n",
    ]
    for md in inputs:
        out = apply_edits(md, [])
        assert out == md, (
            f"empty-edit perturbed the markdown. input={md!r}, output={out!r}"
        )


# ---------------------------------------------------------------------------
# HTML blocks — `<div># X</div>` must not be parsed as a heading.
# ---------------------------------------------------------------------------

def test_html_block_does_not_create_phantom_headings():
    """HTML blocks (CommonMark §4.6) are opaque to the section scanner —
    a `#` line inside `<div>...</div>` is NOT a heading anchor.

    Resolved in IMPL commit `be5b299` (MD-Q1): the parser tracks an
    in-HTML-block flag and suppresses heading detection while inside.
    """
    md = (
        "# Real Heading\n\n"
        "<div>\n"
        "# Not a heading inside HTML\n"
        "</div>\n\n"
        "Body text.\n"
    )
    _, sections = parse_sections(md)
    titles = [s.title for s in sections]
    assert "Real Heading" in titles
    assert "Not a heading inside HTML" not in titles, (
        "HTML-block content treated as a heading; would let STALE_UPDATE's "
        "find_section resolve to a phantom 'section' that has no body to edit"
    )


def test_inline_html_does_not_break_heading_scan():
    """A heading line followed by HTML doesn't confuse the heading detector."""
    md = (
        "# Title <small>(beta)</small>\n\n"
        "Body.\n\n"
        "## Subsection\n\n"
        "More body.\n"
    )
    _, sections = parse_sections(md)
    titles = [s.title for s in sections]
    # The leading `#` is what matters; HTML in the title text is allowed.
    assert any("Title" in t for t in titles)
    assert "Subsection" in titles


# ---------------------------------------------------------------------------
# Deeply nested heading_path — suffix matching at depth.
# ---------------------------------------------------------------------------

def test_deeply_nested_heading_path_resolves():
    """5-level heading hierarchy. `find_section` matches by suffix —
    requesting just the leaf must still resolve.
    """
    md = (
        "# A\n\n"
        "## B\n\n"
        "### C\n\n"
        "#### D\n\n"
        "##### E\n\n"
        "leaf body\n"
    )
    _, sections = parse_sections(md)
    section = find_section(sections, ["E"])
    assert section.title == "E"

    # Fully-qualified path also resolves.
    section = find_section(sections, ["A", "B", "C", "D", "E"])
    assert section.title == "E"


# ---------------------------------------------------------------------------
# Empty section body — heading immediately followed by next heading.
# ---------------------------------------------------------------------------

def test_replace_empty_section_body_works():
    """A section heading with no body content (next heading immediately
    after) is a degenerate case. `replace_section_body` must still apply.
    """
    md = "# A\n## B\n# C\n\nbody of C\n"
    edits = [{"op": "replace_section_body", "heading_path": ["A"],
              "new_body": "filled in"}]
    out = apply_edits(md, edits)
    assert "filled in" in out
    # The siblings must remain untouched.
    assert "# C" in out
    assert "body of C" in out


# ---------------------------------------------------------------------------
# CRLF preservation through edits (Windows authors edit-batch input/output).
# ---------------------------------------------------------------------------

def test_crlf_input_does_not_explode():
    """Markdown with \\r\\n line endings should at least parse without
    errors. (Whether output preserves CRLF is a separate design call;
    document current behaviour.)
    """
    md = "# A\r\n\r\nbody\r\n"
    # parse_sections must tolerate it.
    _, sections = parse_sections(md)
    assert any(s.title == "A" for s in sections)


# ---------------------------------------------------------------------------
# Backtick-heading normalization (prod conflict #16, stuck 3 days, 2026-07-18)
# ---------------------------------------------------------------------------

_BACKTICK_DOC = """# Architecture & Core Components

## Core Component: `NotificationPublisher<T>`

intro text

### Public API

old api text

## DTO: ServiceReadinessResult

### State Relationships

old state text
"""


def test_find_section_matches_heading_without_backticks():
    """The LLM reliably emits the RENDERED heading text (no inline-code
    backticks); exact match fails, the normalized retry must succeed.
    This exact shape kept prod conflict #16 pending for 3 days."""
    _, sections = parse_sections(_BACKTICK_DOC)
    sec = find_section(
        sections, ["Core Component: NotificationPublisher<T>", "Public API"])
    assert sec.path[-1] == "Public API"


def test_find_section_exact_match_still_wins():
    _, sections = parse_sections(_BACKTICK_DOC)
    sec = find_section(
        sections, ["Core Component: `NotificationPublisher<T>`", "Public API"])
    assert sec.path[-1] == "Public API"


def test_apply_edits_with_backtickless_heading_path():
    new = apply_edits(_BACKTICK_DOC, [
        {"op": "replace_section_body",
         "heading_path": ["Core Component: NotificationPublisher<T>",
                          "Public API"],
         "new_body": "new api text"},
    ])
    assert "new api text" in new and "old api text" not in new


def test_normalized_match_still_raises_on_ambiguity():
    doc = "# T\n\n## `X`\n\na\n\n## X\n\nb\n"
    _, sections = parse_sections(doc)
    import pytest as _pt
    from api.wiki_markdown import HeadingAmbiguous, HeadingNotFound
    # exact match resolves the plain one
    assert find_section(sections, ["X"]).path[-1] == "X"
    # a backtickless needle that normalizes onto BOTH must stay ambiguous…
    # exact tier already matches "X" uniquely, so use a needle matching neither
    # exactly: "`X`" exact-matches the first — verify no false ambiguity.
    assert find_section(sections, ["`X`"]).path[-1] == "`X`"
    # and a needle that exact-matches nothing but normalizes onto both must
    # raise AMBIGUITY specifically (codex CR-002: accepting HeadingNotFound
    # too would let the normalized tier regress silently).
    with _pt.raises(HeadingAmbiguous):
        find_section(sections, [" X "])

"""Markdown section parser + structured-edit applier.

Used by the `STALE_UPDATE` updater to apply LLM-emitted edit instructions
in place rather than rewriting the whole page from scratch. See
`docs/SCHEDULER_UI.md` §10 Phase B and the LLM prompt in
`api/wiki_prompts/stale_update_in_place.txt`.

The grammar this module operates on is "ATX-style markdown headings" —
lines starting with `#`, `##`, `###`, etc. Setext headings (underlined
with `===` / `---`) are NOT supported; the existing wiki pipeline emits
ATX everywhere so this is fine in practice.

Code blocks delimited by triple-backticks are skipped when scanning for
headings — a `### Examples` line inside a code fence is not a heading.

A *section* is the run of lines from a heading line down to the line
before the next heading at the same or higher level (or end of file).
The section's *body* excludes its own heading line; the heading is
preserved verbatim across edits.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional


HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
CODE_FENCE_RE = re.compile(r"^(\s*)(```|~~~)")
# HTML block detection — CommonMark §4.6 type-6 style (block-level tags
# at column 0). Wiki pages may contain `<div>`, `<details>`, `<table>`,
# etc.; everything between opener and matching closer is opaque, just
# like a code fence. Inline HTML inside a paragraph is NOT a block.
HTML_BLOCK_OPEN_RE = re.compile(r"^<([A-Za-z][A-Za-z0-9-]*)(?:\s|>|/>|$)")
HTML_BLOCK_CLOSE_RE = re.compile(r"^</([A-Za-z][A-Za-z0-9-]*)\s*>")


# ---------------------------------------------------------------------------
# Validation errors
# ---------------------------------------------------------------------------

class EditError(ValueError):
    """Base for all edit-batch validation failures."""


class HeadingNotFound(EditError):
    """A heading_path resolved to zero sections.

    `heading_path` carries the (LLM-supplied) path STRUCTURALLY so consumers
    that persist diagnostics can redact per element instead of trusting the
    interpolated message text (analytics allowlist, branch risk review B3
    round 2)."""

    def __init__(self, msg: str, heading_path: Optional[list] = None):
        super().__init__(msg)
        self.heading_path = heading_path


class HeadingAmbiguous(EditError):
    """A heading_path resolved to more than one section. Carries the
    structured `heading_path` for the same redaction contract as
    HeadingNotFound."""

    def __init__(self, msg: str, heading_path: Optional[list] = None):
        super().__init__(msg)
        self.heading_path = heading_path


class InvalidEditOp(EditError):
    """Edit `op` is unknown or required field is missing."""


# ---------------------------------------------------------------------------
# Section parser
# ---------------------------------------------------------------------------

@dataclass
class Section:
    level: int                     # 1..6 (number of leading #)
    title: str                     # heading text, trimmed
    heading_line_idx: int          # 0-based line index of the heading
    body_start_idx: int            # 0-based line index of the first body line
    body_end_idx: int              # 0-based exclusive index where the section ends
    path: tuple[str, ...] = field(default_factory=tuple)
    # `path` is the chain of titles from H1 down through this section's
    # parent headings, plus this section's own title at the end.

    def __repr__(self) -> str:  # nicer assertion failures
        return f"Section({'/'.join(self.path)!r}, level={self.level})"


def parse_sections(markdown: str) -> tuple[list[str], list[Section]]:
    """Return (lines, sections).

    `lines` is the input split with newlines stripped; the caller is
    expected to re-join with `\n` after editing. `sections` is in
    document order.
    """
    lines = markdown.splitlines()
    sections: list[Section] = []
    in_code = False
    fence_marker: Optional[str] = None
    fence_indent = ""
    # HTML block tracking — opaque container; headings inside are
    # treated as text per CommonMark §4.6.
    in_html = False
    html_tag: Optional[str] = None

    parents: list[Section] = []  # stack of currently-open ancestors
    for i, line in enumerate(lines):
        # Code fences take precedence over HTML detection so that an
        # HTML-looking line inside ``` still doesn't parse.
        if not in_html:
            m_fence = CODE_FENCE_RE.match(line)
            if m_fence:
                indent, marker = m_fence.group(1), m_fence.group(2)
                if not in_code:
                    in_code = True
                    fence_marker = marker
                    fence_indent = indent
                elif marker == fence_marker and indent == fence_indent:
                    in_code = False
                    fence_marker = None
                    fence_indent = ""
                continue
        if in_code:
            continue

        # HTML block boundaries.
        if not in_html:
            m_open = HTML_BLOCK_OPEN_RE.match(line)
            if m_open:
                in_html = True
                html_tag = m_open.group(1).lower()
                # If the same line also closes the same tag (e.g.
                # `<div>foo</div>`), leave in_html=False.
                m_close_same = HTML_BLOCK_CLOSE_RE.search(line)
                if m_close_same and m_close_same.group(1).lower() == html_tag:
                    in_html = False
                    html_tag = None
                continue
        else:
            m_close = HTML_BLOCK_CLOSE_RE.match(line)
            if m_close and m_close.group(1).lower() == html_tag:
                in_html = False
                html_tag = None
            continue

        m = HEADING_RE.match(line)
        if not m:
            continue
        level = len(m.group(1))
        title = m.group(2).strip()

        # Pop parents whose level is >= this heading.
        while parents and parents[-1].level >= level:
            parents.pop()

        path = tuple(p.title for p in parents) + (title,)
        sec = Section(
            level=level, title=title,
            heading_line_idx=i,
            body_start_idx=i + 1,
            body_end_idx=len(lines),  # filled in on next-heading or eof
            path=path,
        )
        sections.append(sec)
        parents.append(sec)

    # Resolve body_end_idx by walking backwards: each section ends where
    # the next same-or-higher-level section starts.
    for idx, sec in enumerate(sections):
        for j in range(idx + 1, len(sections)):
            if sections[j].level <= sec.level:
                sec.body_end_idx = sections[j].heading_line_idx
                break
        # else: stays at len(lines) — runs to EOF.
    return lines, sections


def _norm_heading(text: str) -> str:
    """Normalize a heading for lenient matching: strip inline-code backticks
    and collapse runs of whitespace. Case is preserved (headings differing
    only by case are genuinely different)."""
    return re.sub(r"\s+", " ", text.replace("`", "")).strip()


def find_section(
    sections: list[Section], heading_path: list[str],
) -> Section:
    """Return the unique section whose `path` ends with `heading_path`.

    `heading_path` is a *suffix match* — the LLM may emit just
    `["Authentication", "Tokens"]` even if the page has H1 above. Match
    against the tail of `path` so the suffix is enough to disambiguate
    from a sibling `["API", "Tokens"]`.
    """
    if not heading_path:
        raise InvalidEditOp("heading_path must not be empty")
    needle = tuple(heading_path)
    n = len(needle)
    matches = [s for s in sections if s.path[-n:] == needle]
    if not matches:
        # Normalized retry (prod conflict #16, stuck 3 days, 2026-07-18): a
        # heading like "Core Component: `NotificationPublisher<T>`" carries
        # inline-code backticks, but the LLM reliably emits the RENDERED text
        # (no backticks) — exact comparison then never matches and the edit
        # dead-ends in HeadingNotFound every run. Compare with backticks
        # stripped and whitespace collapsed on BOTH sides; exact matches
        # (above) always win, and the ambiguity guard still applies.
        norm_needle = tuple(_norm_heading(h) for h in needle)
        matches = [
            s for s in sections
            if tuple(_norm_heading(h) for h in s.path[-n:]) == norm_needle
        ]
    if not matches:
        raise HeadingNotFound(
            f"No section matches heading_path={heading_path!r}",
            heading_path=list(heading_path),
        )
    if len(matches) > 1:
        raise HeadingAmbiguous(
            f"heading_path={heading_path!r} matches {len(matches)} sections: "
            f"{[m.path for m in matches]}. Provide a longer path to disambiguate.",
            heading_path=list(heading_path),
        )
    return matches[0]


# ---------------------------------------------------------------------------
# Edit application
# ---------------------------------------------------------------------------

VALID_OPS = {"replace_section_body", "append_after_section", "remove_section"}


def _normalise_body(text: str) -> list[str]:
    """Split user-supplied markdown into lines, ensuring the final
    section body has exactly one trailing blank line for readability."""
    lines = text.splitlines()
    # Trim trailing empties, then add one back so the next heading has
    # vertical breathing room when joined.
    while lines and not lines[-1].strip():
        lines.pop()
    if lines:
        lines.append("")
    return lines


def apply_edits(markdown: str, edits: list[dict]) -> str:
    """Apply the validated edit batch to `markdown`. Returns new markdown.

    Strategy:
    - Parse once.
    - Resolve every edit's heading_path to a Section *before* applying any
      edit (so an earlier `remove_section` doesn't invalidate a later
      lookup).
    - Convert each edit into (start_line, end_line, replacement_lines).
    - Sort replacement spans in reverse order and splice into `lines`.

    Raises `EditError` (or a subclass) on any validation failure. The
    caller is responsible for retrying / falling back; this function
    NEVER returns partially-applied content.
    """
    if not edits:
        return markdown

    lines, sections = parse_sections(markdown)
    spans: list[tuple[int, int, list[str]]] = []

    for raw_edit in edits:
        op = raw_edit.get("op")
        if op not in VALID_OPS:
            raise InvalidEditOp(
                f"Unknown op={op!r}. Valid: {sorted(VALID_OPS)}"
            )
        heading_path = raw_edit.get("heading_path")
        if not isinstance(heading_path, list) or not heading_path:
            raise InvalidEditOp(
                f"op={op!r} requires non-empty heading_path list; got {heading_path!r}"
            )
        section = find_section(sections, heading_path)

        if op == "replace_section_body":
            new_body = raw_edit.get("new_body")
            if not isinstance(new_body, str):
                raise InvalidEditOp(
                    "replace_section_body requires `new_body` (str)"
                )
            spans.append((
                section.body_start_idx,
                section.body_end_idx,
                _normalise_body(new_body),
            ))
        elif op == "append_after_section":
            new_md = raw_edit.get("new_markdown")
            if not isinstance(new_md, str):
                raise InvalidEditOp(
                    "append_after_section requires `new_markdown` (str)"
                )
            spans.append((
                section.body_end_idx,
                section.body_end_idx,
                _normalise_body(new_md),
            ))
        elif op == "remove_section":
            spans.append((
                section.heading_line_idx,
                section.body_end_idx,
                [],
            ))

    # Validate non-overlap. If two spans overlap, the LLM emitted
    # contradictory edits — refuse the batch.
    spans_sorted = sorted(spans, key=lambda s: (s[0], s[1]))
    for prev, cur in zip(spans_sorted, spans_sorted[1:]):
        if cur[0] < prev[1]:
            raise EditError(
                f"Overlapping edits: {prev[0]}..{prev[1]} and {cur[0]}..{cur[1]}"
            )

    # Splice in reverse so earlier offsets remain valid.
    out = list(lines)
    for start, end, repl in sorted(spans, key=lambda s: -s[0]):
        out[start:end] = repl

    # Re-join. Match the original's trailing-newline state exactly so
    # round-tripping a no-trailing-newline file doesn't introduce one,
    # and a normal one keeps its terminator.
    text = "\n".join(out)
    if markdown.endswith("\n"):
        if not text.endswith("\n"):
            text += "\n"
    else:
        text = text.rstrip("\n")
    return text

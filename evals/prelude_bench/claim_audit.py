"""exp/3 claim-audit mechanics: units, citations, resolution.

Everything here is deterministic, zero-LLM code — the frozen substrate the
audit judges on top of. Design contract: docs/research/
context-architecture-2026-08/exp3-design.md (v3).

- `split_units`   — mechanical claim units with stable ids (§2).
- `is_eligible`   — identifier-anchored or quantitative concreteness (§2).
- `parse_citation_line` / `resolve_citation` — the citation grammar over
  the 12 observed shapes, fail-closed resolution (§4).
- `scope_citations` — block-scoped attachment, never section-wide (§4).

Verdict folding and bundling build on these; they must not re-implement
any of it.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Units (§2)
# ---------------------------------------------------------------------------

# Lines that can never be claims, checked BEFORE eligibility: a citation
# line's own identifiers would otherwise qualify it as a "claim".
_CITE_LINE = re.compile(r"^\**\s*Sources?\s*:", re.I)
_HEADING = re.compile(r"^#{1,6}\s")
_TABLE_SEP = re.compile(r"^\|[\s:|-]+\|?\s*$")
_LINK_ONLY = re.compile(r"^\[?!?\[[^\]]*\]\([^)]*\)\]?\s*$")
_BANNER = re.compile(r"^>")

# Eligibility: a concrete identifier...
_IDENT = re.compile(
    r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b"      # CamelCase >= 2 humps
    r"|`[^`]+`"                                     # backticked symbol
    r"|\b(?:GET|POST|PUT|DELETE|PATCH)\s+/\S+"      # endpoint verb+path
    r"|/api/\S+"                                    # endpoint path
    r"|\b[a-z_]+(?:\.[a-z_]+){2,}\b")               # dotted constant
# ...or a quantitative assertion ("retried every 30 seconds" has no
# identifier but is concrete and falsifiable).
_QUANT = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:seconds?|minutes?|hours?|days?|ms|retries|times"
    r"|attempts?|entries|records|bytes|kb|mb|%)\b"
    r"|\bdefaults?\s+to\b|\bat\s+most\b|\bat\s+least\b|\bexactly\s+\d+",
    re.I)

_SENT_SPLIT = re.compile(r"(?<=[.;])\s+(?=[A-Z`])")


@dataclass(frozen=True)
class Unit:
    page: str            # module-qualified page id, e.g. "alpha/page-3"
    block_index: int
    unit_index: int
    char_span: tuple     # (start, end) within the page text
    kind: str            # sentence | table_row | list_item
    text: str

    @property
    def uid(self) -> str:
        return f"{self.page}#b{self.block_index}u{self.unit_index}"


def _blocks(page_md: str):
    """Yield (block_index, start_offset, block_text) for contiguous blocks,
    skipping fenced code and <details> wholesale."""
    lines = page_md.split("\n")
    i = 0
    bi = 0
    offset = 0
    offsets = []
    for l in lines:
        offsets.append(offset)
        offset += len(l) + 1
    while i < len(lines):
        line = lines[i]
        if re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line).group(1)
            i += 1
            while i < len(lines):
                m = re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", lines[i])
                if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                    i += 1
                    break
                i += 1
            continue
        if line.lstrip().startswith("<details"):
            while i < len(lines) and "</details>" not in lines[i]:
                i += 1
            i += 1
            continue
        if not line.strip():
            i += 1
            continue
        start = i
        while i < len(lines) and lines[i].strip() and \
                not lines[i].lstrip().startswith("<details") and \
                not re.match(r"^ {0,3}(`{3,}|~{3,})", lines[i]):
            i += 1
        yield bi, offsets[start], "\n".join(lines[start:i])
        bi += 1


def split_units(page: str, page_md: str) -> list[Unit]:
    """Mechanical unit extraction. Excluded line kinds never become units."""
    out: list[Unit] = []
    for bi, boff, block in _blocks(page_md):
        ui = 0
        loff = boff
        for line in block.split("\n"):
            stripped = line.strip()
            advance = len(line) + 1
            if (not stripped or _CITE_LINE.match(stripped)
                    or _HEADING.match(stripped) or _TABLE_SEP.match(stripped)
                    or _LINK_ONLY.match(stripped) or _BANNER.match(stripped)):
                loff += advance
                continue
            if stripped.startswith("|"):
                out.append(Unit(page, bi, ui, (loff, loff + len(line)),
                                "table_row", stripped))
                ui += 1
            elif re.match(r"^[-*+]\s|^\d+\.\s", stripped):
                out.append(Unit(page, bi, ui, (loff, loff + len(line)),
                                "list_item", stripped))
                ui += 1
            else:
                pos = 0
                for sent in _SENT_SPLIT.split(stripped):
                    sent = sent.strip()
                    if sent:
                        out.append(Unit(page, bi, ui,
                                        (loff + pos, loff + pos + len(sent)),
                                        "sentence", sent))
                        ui += 1
                        pos += len(sent) + 1
            loff += advance
    return out


def is_eligible(unit_text: str) -> bool:
    """Identifier-anchored OR quantitative — the declared population (§2)."""
    return bool(_IDENT.search(unit_text) or _QUANT.search(unit_text))


def has_identifier(unit_text: str) -> bool:
    """Whether the N (name) binary is applicable for this unit (§6)."""
    return bool(_IDENT.search(unit_text))


# ---------------------------------------------------------------------------
# Citations (§4)
# ---------------------------------------------------------------------------

@dataclass
class Citation:
    raw: str
    name: str                    # basename or path as written
    ranges: list = field(default_factory=list)   # [(start, end)] 1-based
    resolved_path: Optional[str] = None
    status: str = "unresolved"   # resolved | unresolved


_RANGE = re.compile(r"(\d+)(?:\s*-\s*(\d+))?")


def parse_citation_line(line: str) -> list[Citation]:
    """Parse one `Sources:` line into citations.

    Covers the 12 observed shapes: optional bold markers, optional
    backticks, optional markdown-link wrapper, `:line` / `:a-b` /
    `:a-b, c-d` range lists, path or bare basename. Splits multiple
    citations on commas that do NOT continue a range list.
    """
    body = re.sub(r"^\**\s*Sources?\s*:\s*", "", line.strip(), flags=re.I)
    body = body.rstrip("*").strip()
    parts = []
    depth = 0
    cur = ""
    for ch in body:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0 and not re.search(r":[\d\s,-]*$", cur):
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)

    out = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        m = re.search(r"\[([^\]]+)\]\(([^)]*)\)", p)
        text = m.group(1) if m else p
        text = text.strip("`* ").strip()
        nm = re.match(r"([^:]+?)(?::([\d\s,-]+))?$", text)
        if not nm:
            out.append(Citation(raw=p, name=text))
            continue
        name = nm.group(1).strip().strip("`")
        ranges = []
        ok = True
        if nm.group(2):
            for rm in _RANGE.finditer(nm.group(2)):
                a = int(rm.group(1))
                b = int(rm.group(2)) if rm.group(2) else a
                if b < a or a < 1:
                    ok = False
                ranges.append((a, b))
        c = Citation(raw=p, name=name, ranges=ranges)
        if not ok:
            c.status = "unresolved"
            c.resolved_path = None
        out.append(c)
    return out


def resolve_citation(c: Citation, header_files: list[str],
                     tree_index: dict[str, list[str]],
                     line_counts: Optional[dict] = None) -> Citation:
    """Fail-closed resolution (§4).

    Order: exact path in the tree; page-header "Relevant source files"
    match on basename; unique basename in the tree. Ambiguity, absence,
    malformed or out-of-range lines all leave status `unresolved` — the
    audit refuses to guess which of 1,920 duplicated basenames was meant.
    """
    if any(b < a or a < 1 for a, b in c.ranges):
        return c
    base = os.path.basename(c.name)
    candidates: list[str] = []
    if "/" in c.name:
        candidates = [p for p in tree_index.get(base, []) if p.endswith(c.name)]
    if not candidates:
        hdr = [h for h in header_files if os.path.basename(h) == base]
        if len(hdr) == 1:
            candidates = [p for p in tree_index.get(base, [])
                          if p.endswith(hdr[0])] or hdr
    if not candidates:
        tree = tree_index.get(base, [])
        if len(tree) == 1:
            candidates = tree
    if len(candidates) != 1:
        return c
    path = candidates[0]
    if line_counts is not None:
        n = line_counts.get(path)
        if n is not None and any(b > n for _, b in c.ranges):
            return c
    c.resolved_path = path
    c.status = "resolved"
    return c


def scope_citations(page_md: str, units: list[Unit]) -> dict[str, list[str]]:
    """uid -> raw citation lines, block-scoped (§4).

    An inline citation covers exactly its own unit; a citation-only line
    covers every unit of the immediately preceding contiguous block; it
    never reaches further back.
    """
    out: dict[str, list[str]] = {}
    blocks = list(_blocks(page_md))
    by_block: dict[int, list[Unit]] = {}
    for u in units:
        by_block.setdefault(u.block_index, []).append(u)

    for idx, (bi, _off, block) in enumerate(blocks):
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        cite_lines = [l for l in lines if _CITE_LINE.match(l)]
        non_cite = [l for l in lines if not _CITE_LINE.match(l)]
        if cite_lines and non_cite:
            # citation embedded in a content block: covers this block's units
            for u in by_block.get(bi, []):
                out.setdefault(u.uid, []).extend(cite_lines)
        elif cite_lines and not non_cite and idx > 0:
            prev_bi = blocks[idx - 1][0]
            for u in by_block.get(prev_bi, []):
                out.setdefault(u.uid, []).extend(cite_lines)
    # inline `Sources:` inside a unit's own text
    for u in units:
        if _CITE_LINE.search(u.text) or re.search(r"Sources?\s*:", u.text):
            m = re.search(r"(Sources?\s*:.*)$", u.text)
            if m:
                out.setdefault(u.uid, []).append(m.group(1))
    return out


def build_tree_index(worktree: str) -> tuple[dict, dict]:
    """basename -> [relative paths]; path -> line count. One pass, cached by
    callers. Excludes VCS internals."""
    idx: dict[str, list[str]] = {}
    counts: dict[str, int] = {}
    for root, dirs, files in os.walk(worktree):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            full = os.path.join(root, f)
            rel = os.path.relpath(full, worktree)
            idx.setdefault(f, []).append(rel)
            try:
                with open(full, "rb") as fh:
                    counts[rel] = fh.read().count(b"\n") + 1
            except OSError:
                pass
    return idx, counts

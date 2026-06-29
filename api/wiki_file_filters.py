"""Shared file-level filter matching for generation (Exclude/Include files).

The onboarding + Regenerate UI exposes four filters: excluded/included
directories AND excluded/included files. Directory filters are applied by the
os.walk dir-pruning in wiki_analysis. THIS module is the single source of truth
for the *file*-level filters so the scanner, analyzer, and page collector can't
drift (previously excluded_files/included_files were stored but never applied).

Semantics (gitignore-like, NOT substring):
- Patterns are newline-separated; blank lines and '#'-comments are ignored.
- Paths are normalized repo-relative POSIX: leading './' stripped, '\\' -> '/'.
- A pattern containing '/' matches the full repo-relative path; a pattern with
  no '/' matches the basename anywhere in the tree.
- Globs: '*' matches within a path segment, '**' matches across segments,
  '?' matches one non-'/' char. Exact paths (e.g. 'README.md') also work.
- A file is allowed iff: (no includes OR it matches an include) AND it matches
  no exclude. Exclusion always wins.
- Patterns that are absolute or escape the repo root ('..') are dropped.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Optional


def parse_patterns(raw: Optional[str]) -> list[str]:
    """Newline-separated raw text -> normalized, de-duped pattern list."""
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        p = line.strip()
        if not p or p.startswith("#"):
            continue
        p = p.replace("\\", "/")
        if p.startswith("/"):
            continue  # absolute path — not repo-relative, drop
        while p.startswith("./"):
            p = p[2:]
        p = p.rstrip("/")
        # Drop empties and anything that tries to escape the repo root.
        if not p or ".." in p.split("/"):
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _norm_rel(rel_path: str) -> str:
    p = rel_path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


@lru_cache(maxsize=2048)
def _compile(pattern: str) -> re.Pattern:
    """Translate a glob pattern to a regex. '**' crosses '/', '*' does not."""
    i, n = 0, len(pattern)
    out = ["^"]
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 3] == "**/":
                out.append("(?:.*/)?")  # zero or more leading dirs
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _matches(pattern: str, rel_path: str) -> bool:
    rel = _norm_rel(rel_path)
    if "/" in pattern:
        return _compile(pattern).fullmatch(rel) is not None
    # No slash → match the basename anywhere.
    base = rel.rsplit("/", 1)[-1]
    return _compile(pattern).fullmatch(base) is not None


def is_allowed(rel_path: str, includes: list[str], excludes: list[str]) -> bool:
    """gitignore-like decision: include narrows, exclude wins."""
    if includes and not any(_matches(p, rel_path) for p in includes):
        return False
    if excludes and any(_matches(p, rel_path) for p in excludes):
        return False
    return True


class FileFilter:
    """Pre-parsed, reusable file filter. `allowed(rel_path)` is the predicate.

    `active` is False when no file-level patterns were supplied, so callers can
    cheaply skip filtering entirely (preserving prior behavior exactly)."""

    __slots__ = ("includes", "excludes")

    def __init__(self, included_files: Optional[str], excluded_files: Optional[str]):
        self.includes = parse_patterns(included_files)
        self.excludes = parse_patterns(excluded_files)

    @property
    def active(self) -> bool:
        return bool(self.includes or self.excludes)

    def allowed(self, rel_path: str) -> bool:
        if not self.active:
            return True
        return is_allowed(rel_path, self.includes, self.excludes)

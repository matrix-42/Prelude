#!/usr/bin/env python3
"""
One-shot cleaner: strip Phase-6 revise-pass narration prefixes from wiki
pages that were generated before the revise_page.md prompt was hardened.

Detects leaked openings like:
  - "The page doesn't exist as a file yet…"
  - "I'll generate the comprehensive context page…"
  - "Here is the complete revised page with…"
  - "No existing wiki file to modify…"
  - "The file write needs approval. Here is…"

…and deletes everything before the first real content marker: `<details>`,
`# Heading`, or `---`.

Safe to rerun — no-op if a page already starts with a valid marker.

Usage:
    python3 scripts/clean_page_prefixes.py \\
        --wiki-dir ~/.prelude/wikicache/local__local__fortincm_webservice__en

Options:
    --dry-run   Show what would change without writing.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path


BAD_START_PATTERNS = [
    re.compile(r"^\s*The page doesn't? exist", re.IGNORECASE),
    re.compile(r"^\s*I['']?ll (generate|produce|compose|write|create)", re.IGNORECASE),
    re.compile(r"^\s*I will (generate|produce|compose|write|create)", re.IGNORECASE),
    re.compile(r"^\s*Here is the (complete|revised|enhanced|comprehensive|final)", re.IGNORECASE),
    re.compile(r"^\s*No existing (file|wiki)", re.IGNORECASE),
    re.compile(r"^\s*The file write", re.IGNORECASE),
    re.compile(r"^\s*The tool needs permission", re.IGNORECASE),
    re.compile(r"^\s*Permission needed", re.IGNORECASE),
    re.compile(r"^\s*Now I have", re.IGNORECASE),
    re.compile(r"^\s*I have all", re.IGNORECASE),
    re.compile(r"^\s*The wiki (page|pages)", re.IGNORECASE),
    re.compile(r"^\s*There['']?s no existing", re.IGNORECASE),
    re.compile(r"^\s*The `?docs/`?", re.IGNORECASE),
]

# Markers of real page content (first occurrence → everything before is narration).
CONTENT_MARKERS = ("<details", "# ", "---")


def find_real_start(text: str) -> int:
    """Return the index of the first character of real page content, or 0 if
    the page already starts cleanly."""
    # Quick check: does the page already start with a valid marker?
    stripped = text.lstrip()
    if stripped.startswith(CONTENT_MARKERS):
        return 0  # Already clean — no change.

    # Does any line match a known narration prefix?
    first_line = stripped.splitlines()[0] if stripped else ""
    if not any(p.match(first_line) for p in BAD_START_PATTERNS):
        return 0  # Unfamiliar opener — leave the page untouched.

    # Find the earliest content marker.
    for marker in CONTENT_MARKERS:
        idx = text.find(marker)
        if idx != -1:
            return idx
    return 0  # No marker found anywhere; don't touch.


def clean_file(path: Path, dry_run: bool) -> bool:
    text = path.read_text(encoding="utf-8")
    idx = find_real_start(text)
    if idx == 0:
        return False
    removed = text[:idx].rstrip()
    new_text = text[idx:]
    print(f"  {path.name}: stripping {idx} chars — '{removed[:80]!r}...'")
    if not dry_run:
        path.write_text(new_text, encoding="utf-8")
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wiki-dir", required=True, help="Path to wikicache/<key>/ directory")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    wiki_dir = Path(os.path.expanduser(args.wiki_dir))
    pages_dir = wiki_dir / "pages"
    if not pages_dir.is_dir():
        print(f"ERROR: pages dir not found: {pages_dir}", file=sys.stderr)
        return 1

    changed = 0
    total = 0
    for md in sorted(pages_dir.glob("*.md")):
        total += 1
        if clean_file(md, args.dry_run):
            changed += 1

    verb = "would modify" if args.dry_run else "modified"
    print(f"\nDone. {verb} {changed}/{total} pages.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

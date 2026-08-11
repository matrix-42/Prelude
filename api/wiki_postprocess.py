"""
Post-processing for generated wiki pages.

- backfill_cross_links(): Convert module/service name mentions to markdown links
- generate_index_page(): Build INDEX.md from manifest + page summaries
"""

import logging
import os
import re
from typing import Dict, List, Any, Optional

from api import wiki_storage

logger = logging.getLogger(__name__)


def backfill_cross_links(
    owner: str, repo: str, repo_type: str, language: str,
    page_catalog: Dict[str, tuple],
    branch: Optional[str] = None,
) -> int:
    """
    Scan each .md page file for mentions of other module names or page titles
    and convert them to markdown links.

    Args:
        page_catalog: Maps package name → (page_id, page_title)

    Returns:
        Number of links inserted across all pages
    """
    manifest = wiki_storage.read_manifest(owner, repo, repo_type, language, branch)
    if not manifest:
        return 0

    # Build lookup tables
    # title → (page_id, page_file)
    title_to_link: Dict[str, str] = {}
    pages = manifest.get("wiki_structure", {}).get("pages", [])
    for p in pages:
        pid = p["id"]
        title = p.get("title", "")
        if title and len(title) > 3:
            title_to_link[title] = f"[{title}](./{pid}.md)"

    # Also map service class names to pages via catalog
    service_to_link: Dict[str, str] = {}
    for pkg, (pid, title) in page_catalog.items():
        # Common service name patterns: PolicyService → link to policy page
        service_name = pkg.replace('service', '').replace('Service', '').capitalize() + "Service"
        service_to_link[service_name] = f"[{title}](./{pid}.md)"

    total_links = 0
    pages_dir = wiki_storage.get_pages_dir(owner, repo, repo_type, language, branch)

    for p in pages:
        pid = p["id"]
        page_path = os.path.join(pages_dir, f"{wiki_storage._safe_filename(pid)}.md")
        if not os.path.exists(page_path):
            continue

        with open(page_path, 'r', encoding='utf-8') as f:
            content = f.read()

        original = content
        links_added = 0

        # Replace page title mentions with links (but not inside existing links or headings)
        for title, link in title_to_link.items():
            if title == p.get("title", ""):
                continue  # Don't self-link

            # Pattern: title not already inside [...] or # heading
            # Simple approach: replace only in prose lines (not headings, not inside links, not in code blocks)
            pattern = re.compile(
                r'(?<!\[)(?<!\#\s)(?<!\#\#\s)(?<!`)' +
                re.escape(title) +
                r'(?!\]|\(|`)',
                re.IGNORECASE
            )
            new_content = pattern.sub(link, content, count=2)  # Max 2 replacements per title per page
            if new_content != content:
                links_added += content != new_content
                content = new_content

        if content != original:
            with open(page_path, 'w', encoding='utf-8') as f:
                f.write(content)
            total_links += links_added
            logger.debug(f"Backfilled links in {pid}")

    logger.info(f"Backfilled cross-links in {len(pages)} pages, {total_links} pages modified")
    return total_links


# Substrings that mark LLM narration rather than real page content.
# If a candidate summary line starts with any of these, skip it.
_BAD_SUMMARY_PREFIXES = (
    "the page doesn",           # "The page doesn't exist as a file yet..."
    "i'll generate",
    "i will generate",
    "no existing file",
    "here is the complete",
    "here is the revised",
    "here is the enhanced",
    "now i have",
    "i have all",
    "the file write",
    "the tool needs permission",
    "permission needed",
    "the wiki page",
    "the wiki pages",
    "there's no existing",
    "no existing wiki",
    "- ",                        # Stray source-file bullet that leaked outside <details>
)


def _iter_prose_lines(page_md: str):
    """Yield the clean prose lines AFTER the main `# Heading`.

    Skips frontmatter (`<details>…</details>` source-file disclosures),
    structural markup (headings, blockquotes, tables, fences, bullets),
    and LLM-narration prefixes. This is the shared filter behind the
    1-line summary and the multi-line digest.
    """
    past_heading = False
    skip_details = False
    in_fence = False
    fence_char = ""
    fence_len = 0
    for raw in page_md.split("\n"):
        line = raw.strip()
        if not line:
            continue

        # Elide <details>...</details> blocks (the source-files disclosure).
        if line.startswith("<details"):
            skip_details = True
            continue
        if skip_details:
            if "</details>" in line:
                skip_details = False
            continue

        # Elide fenced blocks (``` / ~~~) INCLUDING their bodies — Mermaid
        # diagrams and code samples are not prose. Fence state must be
        # tracked before the heading check: code comments look like `# x`.
        # CommonMark rules: a fence delimiter allows AT MOST three leading
        # spaces (match the RAW line — deeper indentation is content); a
        # closer must be the same fence character, run length >= the
        # opener, and nothing else on the line. A shorter run or the other
        # marker inside a fence is content, not a closer.
        if not in_fence:
            m = re.match(r"^ {0,3}(`{3,}|~{3,})", raw)
            if m:
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                continue
        else:
            m = re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", raw)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                in_fence = False
            continue

        # Indented code blocks (4+ leading spaces) are content, not prose —
        # this also catches over-indented fence markers, which CommonMark
        # treats as code.
        if raw.startswith("    "):
            continue

        # Track when we cross the main `# Heading`. Content before it is
        # usually LLM chatter.
        if line.startswith("# ") and not past_heading:
            past_heading = True
            continue

        # Skip structural markers.
        if (line.startswith("#") or line.startswith(">") or line.startswith("|")
                or line.startswith("<") or line.startswith("- ")
                or line.startswith("---")):
            continue

        # Skip known narration prefixes.
        low = line.lower()
        if any(low.startswith(p) for p in _BAD_SUMMARY_PREFIXES):
            continue

        if past_heading:
            yield line


def _extract_page_summary(page_md: str, desc_fallback: str = "") -> str:
    """Pick a sensible 1-line summary from a page's markdown.

    Prefers: the first real paragraph AFTER the `# Title` heading, skipping
    frontmatter (`<details>…</details>`, blockquotes, tables, fences), and
    skipping LLM-narration prefixes that leaked through Phase 6 revise.

    Falls back to `desc_fallback` (typically the manifest's `description`
    field) when no clean paragraph can be found.
    """
    if not page_md:
        return desc_fallback

    for line in _iter_prose_lines(page_md):
        return line[:180].rstrip() + ("…" if len(line) > 180 else "")

    return desc_fallback


def extract_page_digest(page_md: str, max_chars: int = 500) -> str:
    """Multi-line semantic digest of a page, for synthesis-prompt inputs.

    Joins the page's clean prose lines (same filter as the 1-line summary)
    up to `max_chars`. Head-slicing a page yields its `<details>` source-file
    list rather than a summary — this is the correct way to feed a page's
    substance to a downstream prompt. Returns '' when the page contains no
    usable prose; the caller chooses its own fallback.
    """
    if not page_md:
        return ""

    out = ""
    for line in _iter_prose_lines(page_md):
        candidate = f"{out} {line}".strip()
        if len(candidate) > max_chars:
            # A single overlong first line still yields a truncated digest.
            if not out:
                out = line[:max_chars].rstrip() + "…"
            break
        out = candidate
    return out


def generate_index_page(
    owner: str, repo: str, repo_type: str, language: str,
    branch: Optional[str] = None,
) -> str:
    """
    Generate an INDEX.md page from the manifest and page summaries.
    Saves it to the pages directory and returns the content.

    Summary precedence per page:
      1. `description` from the manifest's wiki_structure (set at structure-
         determination time — clean, 1-sentence summary).
      2. First real paragraph of the page markdown (skipping frontmatter,
         `<details>`, blockquote banners, tables, and LLM-narration prefixes).
    """
    manifest = wiki_storage.read_manifest(owner, repo, repo_type, language, branch)
    if not manifest:
        return ""

    structure = manifest["wiki_structure"]
    pages = structure.get("pages", [])
    sections = structure.get("sections") or []

    lines = [f"# {structure.get('title', 'Wiki Index')}"]
    lines.append("")
    lines.append(structure.get("description", ""))
    lines.append("")
    lines.append(f"**{len(pages)} pages** | Provider: {manifest.get('provider', 'unknown')} | Model: {manifest.get('model', 'unknown')}")
    lines.append("")
    lines.append("---")
    lines.append("")

    def _summary_for(page: dict) -> str:
        desc = (page.get("description") or "").strip()
        # Clean description from manifest wins unless it's suspiciously short.
        if desc and len(desc) > 20:
            return desc[:220].rstrip() + ("…" if len(desc) > 220 else "")
        content = wiki_storage.read_page(owner, repo, repo_type, language, page["id"], branch)
        return _extract_page_summary(content or "", desc)

    if sections:
        # Organized by sections
        section_map = {s["id"]: s for s in sections}
        root_sections = structure.get("rootSections") or [s["id"] for s in sections]

        listed_page_ids = set()
        for sid in root_sections:
            section = section_map.get(sid)
            if not section:
                continue
            lines.append(f"## {section['title']}")
            lines.append("")
            for page_ref in section.get("pages", []):
                page = next((p for p in pages if p["id"] == page_ref), None)
                if page:
                    listed_page_ids.add(page["id"])
                    summary = _summary_for(page)
                    pkgs = ', '.join(page.get('packages', []))
                    pkg_note = f" `({pkgs})`" if pkgs else ""
                    lines.append(f"- **[{page['title']}](./{page['id']}.md)**{pkg_note} — {summary}")
            lines.append("")

        # List synthesis / cross-reference pages not covered by any section
        orphan_pages = [p for p in pages if p["id"] not in listed_page_ids]
        if orphan_pages:
            lines.append("## Cross-cutting")
            lines.append("")
            for page in orphan_pages:
                summary = _summary_for(page)
                lines.append(f"- **[{page['title']}](./{page['id']}.md)** — {summary}")
            lines.append("")
    else:
        # Flat list
        lines.append("## Pages")
        lines.append("")
        for page in pages:
            summary = _summary_for(page)
            lines.append(f"- **[{page['title']}](./{page['id']}.md)** — {summary}")
        lines.append("")

    content = '\n'.join(lines)
    wiki_storage.save_page(owner, repo, repo_type, language, "INDEX", content, branch)
    logger.info(f"Generated INDEX.md: {len(content)} chars")
    return content

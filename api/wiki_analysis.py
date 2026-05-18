"""
Code analysis and structure parsing for wiki generation.

Contains:
- analyze_codebase(): Phase 1 package scanning (programmatic, no LLM)
- analyze_callgraph(): Phase 2 cross-module dependency map (programmatic, no LLM)
- fetch_local_repo_structure(): File tree + README extraction
- parse_wiki_structure_xml(): XML → dict for wiki structure
- Helper functions: _extract_package_name, _extract_endpoints
"""

import logging
import os
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from typing import Dict, List, Any, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# File tree / README extraction
# ---------------------------------------------------------------------------

def fetch_local_repo_structure(path: str, excluded_dirs: list = None) -> tuple:
    """Fetch file tree and README from a local path. Returns (file_tree, readme).

    excluded_dirs: list of top-level or path-prefix directory names to skip
    (e.g. ['fortincm', 'gui']). Matched against directory NAMES during os.walk.
    """
    file_tree_lines = []
    readme_content = ""
    extra_excludes = set(excluded_dirs or [])
    # Normalise './foo' → 'foo' and strip trailing slashes
    extra_excludes = {d.lstrip('./').rstrip('/') for d in extra_excludes if d}
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in
                   ('__pycache__', 'node_modules', '.venv', 'venv', 'target',
                    'build', 'dist', '.git')
                   and d not in extra_excludes]
        for f in files:
            if f.startswith('.') or f == '__init__.py':
                continue
            rel_dir = os.path.relpath(root, path)
            rel_file = os.path.join(rel_dir, f) if rel_dir != '.' else f
            file_tree_lines.append(rel_file)
            if f.lower() == 'readme.md' and not readme_content:
                try:
                    with open(os.path.join(root, f), 'r', encoding='utf-8') as fh:
                        readme_content = fh.read()
                except Exception:
                    pass
    return '\n'.join(sorted(file_tree_lines)), readme_content


# ---------------------------------------------------------------------------
# Phase 1: Codebase Analysis (programmatic, no LLM)
# ---------------------------------------------------------------------------

def analyze_codebase(repo_path: str, excluded_dirs: list = None) -> tuple:
    """
    Programmatically analyze the codebase and produce a structured report.
    Returns (report_text, packages_dict) where packages_dict maps package names
    to their classified file lists for direct source reading.

    excluded_dirs: list of directory names to skip during walk.
    """
    report_lines = []
    packages = defaultdict(lambda: {
        "files": 0, "controllers": [], "services": [],
        "entities": [], "repos": [], "dtos": [], "configs": [],
        "enums": [], "endpoints": [], "all_files": []
    })
    extra_excludes = {d.lstrip('./').rstrip('/') for d in (excluded_dirs or []) if d}

    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if not d.startswith('.') and d not in
                   ('__pycache__', 'node_modules', '.venv', 'venv', 'target',
                    'build', 'dist', '.git', 'test', 'tests')
                   and d not in extra_excludes]
        for f in files:
            filepath = os.path.join(root, f)
            rel_path = os.path.relpath(filepath, repo_path)
            parts = rel_path.replace('\\', '/').split('/')
            pkg = _extract_package_name(parts)
            if not pkg:
                pkg = "__root__"

            packages[pkg]["files"] += 1
            packages[pkg]["all_files"].append(rel_path)
            basename = os.path.splitext(f)[0]

            if f.endswith(('.java', '.py', '.ts', '.js', '.go', '.rs')):
                if 'Controller' in basename:
                    packages[pkg]["controllers"].append(rel_path)
                    _extract_endpoints(filepath, packages[pkg]["endpoints"])
                elif 'Service' in basename and 'Test' not in basename:
                    packages[pkg]["services"].append(rel_path)
                elif 'Entity' in basename or basename.endswith('Entity'):
                    packages[pkg]["entities"].append(rel_path)
                elif 'Repo' in basename or 'Repository' in basename:
                    packages[pkg]["repos"].append(rel_path)
                elif 'Dto' in basename or 'DTO' in basename or basename.endswith('Vo'):
                    packages[pkg]["dtos"].append(rel_path)
                elif 'Enum' in basename or basename.endswith('Enums') or basename.endswith('Type'):
                    packages[pkg]["enums"].append(rel_path)
                elif 'Config' in basename or 'Configuration' in basename:
                    packages[pkg]["configs"].append(rel_path)

    sorted_pkgs = sorted(packages.items(), key=lambda x: x[1]["files"], reverse=True)

    report_lines.append("=" * 60)
    report_lines.append("CODEBASE ANALYSIS REPORT")
    report_lines.append("=" * 60)
    report_lines.append(f"Total packages: {len(sorted_pkgs)}")
    total_files = sum(p["files"] for _, p in sorted_pkgs)
    report_lines.append(f"Total source files: {total_files}")
    report_lines.append("")

    report_lines.append("--- PACKAGE RANKING BY SIZE ---")
    for pkg, info in sorted_pkgs:
        if info["files"] >= 3:
            report_lines.append(f"  {info['files']:4d} files | {pkg}")
    report_lines.append("")

    for pkg, info in sorted_pkgs:
        if info["files"] < 3:
            continue
        report_lines.append(f"=== Package: {pkg} ({info['files']} files) ===")
        _bn = lambda paths: [os.path.splitext(os.path.basename(p))[0] for p in paths]
        if info["controllers"]:
            report_lines.append(f"  Controllers: {', '.join(_bn(info['controllers'][:10]))}")
        if info["services"]:
            report_lines.append(f"  Services: {', '.join(_bn(info['services'][:10]))}")
        if info["entities"]:
            report_lines.append(f"  Entities: {', '.join(_bn(info['entities'][:10]))}")
        if info["repos"]:
            report_lines.append(f"  Repositories: {', '.join(_bn(info['repos'][:10]))}")
        if info["dtos"]:
            report_lines.append(f"  DTOs/VOs: {', '.join(_bn(info['dtos'][:10]))}")
        if info["enums"]:
            report_lines.append(f"  Enums: {', '.join(_bn(info['enums'][:10]))}")
        if info["configs"]:
            report_lines.append(f"  Configs: {', '.join(_bn(info['configs'][:10]))}")
        if info["endpoints"]:
            report_lines.append(f"  REST Endpoints ({len(info['endpoints'])}):")
            for ep in info["endpoints"][:8]:
                report_lines.append(f"    {ep}")
            if len(info["endpoints"]) > 8:
                report_lines.append(f"    ... and {len(info['endpoints']) - 8} more")
        report_lines.append("")

    return '\n'.join(report_lines), dict(packages)


def _extract_package_name(path_parts: List[str]) -> str:
    """Extract meaningful package name from path parts."""
    try:
        if 'java' in path_parts:
            java_idx = path_parts.index('java')
            remaining = path_parts[java_idx + 1:-1]
            if len(remaining) >= 4:
                return remaining[4] if len(remaining) > 4 else remaining[-1]
            elif remaining:
                return remaining[-1]
        if 'src' in path_parts:
            src_idx = path_parts.index('src')
            remaining = path_parts[src_idx + 1:-1]
            if remaining:
                return remaining[0]
        if len(path_parts) > 1:
            return path_parts[-2]
    except (ValueError, IndexError):
        pass
    return ""


def _extract_endpoints(filepath: str, endpoints: list):
    """Extract REST endpoints from a controller file."""
    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read(8000)
        for match in re.finditer(
            r'@(GetMapping|PostMapping|PutMapping|DeleteMapping|PatchMapping|RequestMapping)\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']',
            content
        ):
            method = match.group(1).replace('Mapping', '').upper()
            if method == 'REQUEST':
                method = 'ANY'
            path = match.group(2)
            endpoints.append(f"{method} {path}")
        class_mapping = re.search(
            r'@RequestMapping\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)["\']',
            content[:2000]
        )
        if class_mapping:
            base_path = class_mapping.group(1)
            for i, ep in enumerate(endpoints):
                if not ep.split(' ', 1)[1].startswith(base_path):
                    parts = ep.split(' ', 1)
                    endpoints[i] = f"{parts[0]} {base_path}{parts[1]}"
    except Exception:
        pass


# ---------------------------------------------------------------------------
# XML parser for wiki structure
# ---------------------------------------------------------------------------

def parse_wiki_structure_xml(xml_text: str, expect_sections: bool) -> Dict[str, Any]:
    """Parse the XML wiki structure response into a dict matching WikiStructureModel."""
    xml_text = xml_text.strip()
    if xml_text.startswith("```"):
        xml_text = re.sub(r'^```\w*\n?', '', xml_text)
        xml_text = re.sub(r'\n?```$', '', xml_text)

    # Prefer the full open-to-close block if present.
    match = re.search(r'<wiki_structure>[\s\S]*?</wiki_structure>', xml_text)
    if match:
        xml_text = match.group(0)
    else:
        # Fallback: the LLM sometimes believes it's "continuing" a prior response
        # and emits only the tail, ending with </wiki_structure> but missing the
        # open tag and possibly mid-way through containers. Slice from the first
        # plausible child tag, then balance any closing tags whose openers were
        # dropped by the truncation.
        close_idx = xml_text.rfind('</wiki_structure>')
        if close_idx != -1:
            body = xml_text[:close_idx]
            start_match = re.search(r'<(title|description|sections|pages|section|page)\b', body)
            if start_match:
                body = body[start_match.start():]
                stack: List[str] = []
                unmatched_closes: List[str] = []
                for m in re.finditer(r'<(/?)([a-zA-Z_][\w:-]*)\b[^>]*?(/?)>', body):
                    is_close = m.group(1) == '/'
                    name = m.group(2)
                    self_close = m.group(3) == '/'
                    if is_close:
                        if stack and stack[-1] == name:
                            stack.pop()
                        else:
                            unmatched_closes.append(name)
                    elif not self_close:
                        stack.append(name)
                # Innermost unmatched first; outermost opener must come first.
                prefix = ''.join(f'<{n}>' for n in reversed(unmatched_closes))
                xml_text = '<wiki_structure>\n' + prefix + body + '</wiki_structure>'

    xml_text = re.sub(r'&(?!amp;|lt;|gt;|apos;|quot;)', '&amp;', xml_text)

    root = ET.fromstring(xml_text)

    title = root.findtext('title', 'Wiki')
    description = root.findtext('description', '')

    pages = []
    for page_el in root.iter('page'):
        page_id = page_el.get('id', f'page-{len(pages) + 1}')
        page_title = page_el.findtext('title', f'Page {len(pages) + 1}')
        page_desc = page_el.findtext('description', '')
        importance = page_el.findtext('importance', 'medium')

        file_paths = [fp.text.strip() for fp in page_el.iter('file_path') if fp.text]
        related = [r.text.strip() for r in page_el.iter('related') if r.text]
        pkg_tags = [pkg.text.strip() for pkg in page_el.iter('package') if pkg.text]
        parent_id = page_el.findtext('parent_section') or None

        pages.append({
            "id": page_id,
            "title": page_title,
            "description": page_desc,
            "content": "",
            "filePaths": file_paths,
            "importance": importance,
            "relatedPages": related,
            "packages": pkg_tags,
            "parentId": parent_id,
        })

    sections = []
    root_sections = []
    if expect_sections:
        for section_el in root.iter('section'):
            section_id = section_el.get('id', f'section-{len(sections) + 1}')
            section_title = section_el.findtext('title', '')
            page_refs = [pr.text.strip() for pr in section_el.iter('page_ref') if pr.text]
            sub_refs = [sr.text.strip() for sr in section_el.iter('section_ref') if sr.text]
            sections.append({
                "id": section_id,
                "title": section_title,
                "pages": page_refs,
                "subsections": sub_refs,
            })

        all_sub_refs = set()
        for s in sections:
            for sr in (s.get("subsections") or []):
                all_sub_refs.add(sr)
        root_sections = [s["id"] for s in sections if s["id"] not in all_sub_refs]

    return {
        "id": f"{title.lower().replace(' ', '-')[:30]}",
        "title": title,
        "description": description,
        "pages": pages,
        "sections": sections if sections else None,
        "rootSections": root_sections if root_sections else None,
    }


# ---------------------------------------------------------------------------
# JSON parser for wiki structure (replaces XML; less prone to truncation
# because the LLM is far more reliable with JSON syntax + Markdown code
# fence stripping is trivial)
# ---------------------------------------------------------------------------

def parse_wiki_structure_json(
    json_text: str, expect_sections: bool,
) -> Dict[str, Any]:
    """Parse the JSON wiki structure response into the same dict shape
    `parse_wiki_structure_xml` returns. The LLM is asked to return ONLY
    a JSON object (no fences, no narration); we still strip Markdown
    code fences defensively and slice from the first `{` to the last
    `}` so a stray prefix / suffix doesn't break us.

    Raises ValueError on unrecoverable parse failure.
    """
    import json as _json

    text = (json_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    # Slice to the JSON span — handles trailing prose / partial fences.
    first = text.find("{")
    last = text.rfind("}")
    if first == -1 or last == -1 or last < first:
        raise ValueError("no JSON object found in response")
    payload = text[first : last + 1]

    try:
        data = _json.loads(payload)
    except _json.JSONDecodeError as e:
        raise ValueError(f"invalid JSON: {e}")

    if not isinstance(data, dict):
        raise ValueError(f"top-level JSON must be an object, got {type(data).__name__}")

    title = str(data.get("title") or "Wiki")
    description = str(data.get("description") or "")

    pages_in = data.get("pages") or []
    if not isinstance(pages_in, list):
        raise ValueError("`pages` must be an array")

    pages: List[Dict[str, Any]] = []
    for i, p in enumerate(pages_in):
        if not isinstance(p, dict):
            continue
        page_id = str(p.get("id") or f"page-{i + 1}")
        page_title = str(p.get("title") or f"Page {i + 1}")
        page_desc = str(p.get("description") or "")
        importance = str(p.get("importance") or "medium")
        # Accept both camelCase and snake_case for file_paths / related_pages
        # since past XML used <file_path> and <related>. We accept either
        # to give the LLM some forgiveness, but the prompt asks for
        # snake_case `file_paths` + `related_pages`.
        fp = p.get("file_paths") or p.get("filePaths") or []
        rel = p.get("related_pages") or p.get("relatedPages") or []
        pkgs = p.get("packages") or []
        parent = p.get("parent_section") or p.get("parentId") or None

        pages.append({
            "id": page_id,
            "title": page_title,
            "description": page_desc,
            "content": "",
            "filePaths": [str(x) for x in fp if x],
            "importance": importance,
            "relatedPages": [str(x) for x in rel if x],
            "packages": [str(x) for x in pkgs if x],
            "parentId": str(parent) if parent else None,
        })

    sections: List[Dict[str, Any]] = []
    root_sections: List[str] = []
    if expect_sections:
        sections_in = data.get("sections") or []
        if not isinstance(sections_in, list):
            raise ValueError("`sections` must be an array (or omitted)")
        for i, s in enumerate(sections_in):
            if not isinstance(s, dict):
                continue
            section_id = str(s.get("id") or f"section-{i + 1}")
            section_title = str(s.get("title") or "")
            page_refs = s.get("pages") or []
            sub_refs = s.get("subsections") or []
            sections.append({
                "id": section_id,
                "title": section_title,
                "pages": [str(x) for x in page_refs if x],
                "subsections": [str(x) for x in sub_refs if x],
            })

        all_sub_refs = set()
        for s in sections:
            for sr in (s.get("subsections") or []):
                all_sub_refs.add(sr)
        root_sections = [s["id"] for s in sections if s["id"] not in all_sub_refs]

    return {
        "id": f"{title.lower().replace(' ', '-')[:30]}",
        "title": title,
        "description": description,
        "pages": pages,
        "sections": sections if sections else None,
        "rootSections": root_sections if root_sections else None,
    }


# ---------------------------------------------------------------------------
# File reading helpers (used by deep page generation)
# ---------------------------------------------------------------------------

def read_file_content(repo_path: str, rel_path: str, max_chars: int = 15000) -> str:
    """Read a source file and return its content, capped at max_chars."""
    full_path = os.path.join(repo_path, rel_path)
    if not os.path.isfile(full_path):
        return ""
    try:
        with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
            return f.read(max_chars)
    except Exception:
        return ""


def collect_package_files(page_info: dict, packages_data: dict, repo_path: str) -> dict:
    """
    Collect classified source files for all packages tagged on a page.
    Returns dict with keys: controllers, services, entities, enums, dtos, configs, other
    Each value is a list of (rel_path, content) tuples.
    """
    pkg_names = page_info.get("packages", [])
    result = {"controllers": [], "services": [], "entities": [], "enums": [],
              "dtos": [], "configs": [], "repos": [], "other": []}

    for pkg_name in pkg_names:
        pkg = packages_data.get(pkg_name, {})
        if not pkg:
            for k in packages_data:
                if k.lower().replace('_', '') == pkg_name.lower().replace('_', ''):
                    pkg = packages_data[k]
                    break

        for category in ["controllers", "services", "entities", "enums", "dtos", "configs", "repos"]:
            for fp in pkg.get(category, []):
                content = read_file_content(repo_path, fp)
                if content:
                    result[category].append((fp, content))

    for fp in page_info.get("filePaths", []):
        content = read_file_content(repo_path, fp)
        if content:
            result["other"].append((fp, content))

    return result


# ---------------------------------------------------------------------------
# Phase 2: Cross-module callgraph analysis (programmatic, no LLM)
# ---------------------------------------------------------------------------

def analyze_callgraph(repo_path: str, packages_data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Build a cross-module dependency map by analyzing imports, injections, and events.

    Returns dict keyed by package name:
    {
        "policyservice": {
            "calls": ["campusservice", "auth", "groupservice"],
            "called_by": ["installationv2", "backupservice"],
            "shared_entities": ["AssignmentEntity"],
            "events_published": ["UsageUpdateEvent"],
            "events_consumed": ["PolicyChangeEvent"],
            "injected_services": ["CampusService", "GroupService"],
        }
    }
    """
    callgraph: Dict[str, Dict[str, set]] = {}
    # Map class names to their package for reverse lookup
    class_to_pkg: Dict[str, str] = {}

    # Initialize callgraph for all packages
    for pkg_name in packages_data:
        callgraph[pkg_name] = {
            "calls": set(),
            "called_by": set(),
            "shared_entities": set(),
            "events_published": set(),
            "events_consumed": set(),
            "injected_services": set(),
        }

    # Build class → package mapping from all files
    for pkg_name, pkg_info in packages_data.items():
        for fp in pkg_info.get("all_files", []):
            basename = os.path.splitext(os.path.basename(fp))[0]
            class_to_pkg[basename] = pkg_name

    # Scan ALL files in each package (not just services/controllers/configs).
    # Limiting to Spring-shaped files used to leave non-Spring codebases (CLI
    # tools, plain Java apps) with an empty callgraph and Round 3 skipped.
    for pkg_name, pkg_info in packages_data.items():
        # Use all_files when present; fall back to the typed file lists.
        source_files = pkg_info.get("all_files") or (
            pkg_info.get("services", []) +
            pkg_info.get("controllers", []) +
            pkg_info.get("configs", []) +
            pkg_info.get("entities", []) +
            pkg_info.get("dtos", []) +
            pkg_info.get("enums", [])
        )
        for fp in source_files:
            # Only process Java/Kotlin source — others rarely have parseable
            # package-level imports.
            if not fp.endswith((".java", ".kt", ".kts")):
                continue
            full_path = os.path.join(repo_path, fp)
            if not os.path.isfile(full_path):
                continue
            try:
                with open(full_path, 'r', encoding='utf-8', errors='ignore') as f:
                    content = f.read(20000)
            except Exception:
                continue

            # ---- Detection layer 1: Spring-flavored DI (kept) ----
            for match in re.finditer(
                r'(?:@Autowired|private\s+final)\s+\w*\s*(\w+Service\w*)\s',
                content
            ):
                service_name = match.group(1)
                target_pkg = class_to_pkg.get(service_name)
                if target_pkg and target_pkg != pkg_name:
                    callgraph[pkg_name]["calls"].add(target_pkg)
                    callgraph[pkg_name]["injected_services"].add(service_name)
                    if target_pkg in callgraph:
                        callgraph[target_pkg]["called_by"].add(pkg_name)

            # ---- Detection layer 2: imports of any class declared in our
            # package index. This is the framework-agnostic fallback that
            # makes R3 work for plain Java / CLI / non-Spring codebases.
            # We accept any `import a.b.c.SomeClass;` (or `... .*;`) where
            # SomeClass appears in our class_to_pkg map.
            for match in re.finditer(
                r'^\s*import\s+(?:static\s+)?([\w.]+);', content, re.MULTILINE,
            ):
                fqn = match.group(1)
                # Last segment is the class (or "*"); ignore wildcard imports.
                last = fqn.rsplit(".", 1)[-1]
                if last == "*" or not last:
                    continue
                target_pkg = class_to_pkg.get(last)
                if target_pkg and target_pkg != pkg_name:
                    callgraph[pkg_name]["calls"].add(target_pkg)
                    if target_pkg in callgraph:
                        callgraph[target_pkg]["called_by"].add(pkg_name)
                    # Heuristic: if the class name ends in Entity/Dto/Event,
                    # tag accordingly for richer R3 prompts.
                    if last.endswith("Entity") or last.endswith("Dto"):
                        callgraph[pkg_name]["shared_entities"].add(last)
                        if target_pkg in callgraph:
                            callgraph[target_pkg]["shared_entities"].add(last)

            # ---- Detection layer 3: Spring application-event signals (kept) ----
            for match in re.finditer(r'publishEvent\s*\(\s*new\s+(\w+Event)', content):
                callgraph[pkg_name]["events_published"].add(match.group(1))
            for match in re.finditer(r'@EventListener[\s\S]{0,100}(\w+Event)', content):
                callgraph[pkg_name]["events_consumed"].add(match.group(1))

    # Convert sets to sorted lists for JSON serialization
    result = {}
    for pkg_name, deps in callgraph.items():
        if not any(deps.values()):
            continue  # Skip packages with no cross-references
        result[pkg_name] = {k: sorted(v) for k, v in deps.items()}

    logger.info(f"Callgraph analysis: {len(result)} packages with cross-references")
    return result


def format_callgraph_for_page(
    page_packages: List[str],
    callgraph: Dict[str, Dict[str, Any]],
    page_catalog: Dict[str, str],
) -> str:
    """
    Format the callgraph data relevant to a specific page's packages
    into a human-readable text block for the LLM prompt.

    Args:
        page_packages: Package names this page covers
        callgraph: Full callgraph from analyze_callgraph()
        page_catalog: Maps package names to page titles for cross-linking

    Returns:
        Formatted text block showing this module's dependencies
    """
    lines = []
    for pkg in page_packages:
        deps = callgraph.get(pkg, {})
        if not deps:
            continue

        lines.append(f"=== Cross-module dependencies for package: {pkg} ===")

        calls = deps.get("calls", [])
        if calls:
            lines.append(f"\nThis module CALLS:")
            for target in calls:
                page_title = page_catalog.get(target, target)
                services = deps.get("injected_services", [])
                via = [s for s in services if target.lower() in s.lower()]
                via_str = f" (via {', '.join(via)})" if via else ""
                lines.append(f"  → {target} [{page_title}]{via_str}")

        called_by = deps.get("called_by", [])
        if called_by:
            lines.append(f"\nThis module is CALLED BY:")
            for caller in called_by:
                page_title = page_catalog.get(caller, caller)
                lines.append(f"  ← {caller} [{page_title}]")

        shared = deps.get("shared_entities", [])
        if shared:
            lines.append(f"\nShared entities: {', '.join(shared)}")

        pub = deps.get("events_published", [])
        if pub:
            lines.append(f"\nEvents published: {', '.join(pub)}")

        consumed = deps.get("events_consumed", [])
        if consumed:
            lines.append(f"\nEvents consumed: {', '.join(consumed)}")

        lines.append("")

    return '\n'.join(lines) if lines else "(No cross-module dependencies detected)"

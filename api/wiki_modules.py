"""
wiki_modules.py — discovery, tier classification, and generation.yaml I/O
for Prelude's multi-module generation.

This is the production counterpart of tmp/eval/discover_modules.py (P0).
It exposes:

    discover_modules(repo_path)       → list of module dicts
    classify_tier(file_count)         → "skip" | "small" | "medium" | "large"
    plan_module(module)               → module with content/synth/index counts
    load_generation_yaml(repo_key)    → existing plan, or None
    write_generation_yaml(repo_key, plan)
    render_mechanical_index(module)   → str (markdown)
    migrate_legacy_guidance()         → moves ~/.prelude/guidance/*.md into
                                        each repo's wiki-cache dir

No LLM calls here. This file is safe to import, safe to unit-test.

Spec: docs/MULTI_MODULE_DESIGN.md §3-5, §7-8
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Optional

import yaml

# ---- defaults --------------------------------------------------------------

CODE_EXTS = {
    ".java", ".kt", ".py", ".ts", ".tsx", ".js", ".jsx",
    ".go", ".rs", ".cpp", ".cc", ".c", ".h", ".hpp", ".proto",
}

BUILD_DESCRIPTORS = ("pom.xml", "package.json", "Cargo.toml", "go.mod",
                     "build.gradle", "build.sbt")

TOP_LEVEL_EXCLUDES = ["tools", "docs", "deploy", "config"]

NESTED_EXCLUDES = ["target", "node_modules", "build", "dist",
                   ".venv", "venv", ".git", ".idea", ".vscode", "__pycache__"]

TIER_THRESHOLDS = {
    "skip_below":     5,
    "small_below":   30,
    "medium_below": 300,
}

# Content-page formulas (stored as source strings so generation.yaml is
# hand-editable). Evaluated with a restricted namespace: only `f` + max/min.
CONTENT_FORMULA_SRC = {
    "small":  "1 if f < 15 else 2",
    "medium": "max(5, min(10, 3 + f // 40))",
    "large":  "max(15, min(30, 10 + f // 100))",
}


# Page IDs (= on-disk filenames, hyphen-separated) of the synth pages
# each tier produces.
#   - medium: NONE. The concise structure pipeline's natural page-1 is
#             already an "Architecture Overview" page — generating a
#             second one via arch_overview_condensed would duplicate.
#             Medium relies on structure pipeline output only.
#             (arch_overview_condensed.md is kept on disk in case we
#             want it back as part of a dedicated structure_medium.md.)
#   - large:  structure_deep.md's output plan includes these four by
#             name, and the generator writes them via rounds 1-4.
SYNTH_PAGES = {
    "small":  [],
    "medium": [],
    "large":  ["architecture-overview", "api-reference",
               "business-flows", "data-aggregation-patterns"],
}

MIN_FILES_FOR_MODULE = 5

# Rough call estimates (used only for preview; record.totals is populated
# from real generator telemetry at runtime).
LLM_CALLS_PER_CONTENT_PAGE = 4   # round 1-4
LLM_CALLS_PER_SYNTH_PAGE = 1
LLM_CALLS_REPO_LANDING = 2        # structure + compose
LLM_CALL_COST_USD = 0.04          # calibrated avg


# ---- discovery -------------------------------------------------------------



logger = logging.getLogger(__name__)

def count_source_files(root: Path,
                       nested_excludes: list[str] = NESTED_EXCLUDES) -> int:
    """Count pure-source files under root, pruning nested_excludes and
    hidden dirs at any depth."""
    total = 0
    for _, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and d not in nested_excludes]
        for fn in filenames:
            if Path(fn).suffix.lower() in CODE_EXTS:
                total += 1
    return total


def has_build_descriptor(path: Path) -> bool:
    return any((path / d).exists() for d in BUILD_DESCRIPTORS)


def discover_modules(
    repo_path: Path,
    top_level_excludes: Optional[list[str]] = None,
    nested_excludes: Optional[list[str]] = None,
    min_files: int = MIN_FILES_FOR_MODULE,
    include: Optional[list[str]] = None,
) -> list[dict]:
    """Scan repo_path's direct children and return module descriptors.

    A directory is a module iff it has a build descriptor OR at least
    min_files source files (recursive, pruning nested_excludes).

    If `include` is provided (list of module names — matched
    case-insensitively against both display_name and lowercased name),
    only modules in that set are returned. Useful for one-off scoped
    runs ("regenerate only Coordinator") and for staged rollouts.
    """
    tle = top_level_excludes if top_level_excludes is not None else TOP_LEVEL_EXCLUDES
    ne = nested_excludes if nested_excludes is not None else NESTED_EXCLUDES
    include_set = {s.lower() for s in include} if include else None
    modules = []
    for child in sorted(repo_path.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name in tle or child.name in ne:
            continue
        if include_set is not None and child.name.lower() not in include_set:
            continue
        fc = count_source_files(child, ne)
        hd = has_build_descriptor(child)
        if fc < min_files and not hd:
            continue
        # A source dir named like a reserved synthetic module would collide
        # with that subsystem's output dir under modules/ (FAQ_DESIGN §3.5).
        # Suffix its module NAME (output path); display/path stay truthful.
        from api.wiki_storage import RESERVED_SYNTHETIC_MODULES
        _name = child.name.lower()
        if _name in RESERVED_SYNTHETIC_MODULES:
            logger.warning(f"discover_modules: source dir {child.name!r} "
                           f"collides with a reserved module name — output "
                           f"renamed to {_name}-src")
            _name = f"{_name}-src"
        modules.append({
            "name": _name,
            "display_name": child.name,
            "path": child.name,
            "file_count": fc,
            "has_descriptor": hd,
        })
    return modules


def ensure_modules(
    repo_path: Path,
    modules: list[dict],
    repo_name: str,
    include: Optional[list[str]] = None,
    nested_excludes: Optional[list[str]] = None,
) -> list[dict]:
    """Ensure at least one module exists for orchestrator routing.

    When fewer than 2 modules found and no include-filter was used, wrap
    the whole repo as one synthetic root module. When `include` is non-empty
    the caller explicitly scoped generation — return the filtered result
    unchanged so that scope is honoured (do NOT collapse to whole-repo root).
    """
    if len(modules) >= 2:
        return modules
    if include:          # user scoped with included_dirs — honour as-is
        return modules
    import re as _re
    ne = nested_excludes if nested_excludes is not None else NESTED_EXCLUDES
    fc = count_source_files(repo_path, ne)
    slug = _re.sub(r"[^a-z0-9_-]", "-", repo_name.lower()).strip("-") or "root"
    from api.wiki_storage import RESERVED_SYNTHETIC_MODULES
    if slug in RESERVED_SYNTHETIC_MODULES:
        # A repo literally named "prelude-faq" must not claim the FAQ
        # subsystem's output dir (S4R #6 — the synthetic-root path).
        logger.warning(f"ensure_modules: repo slug {slug!r} is reserved — "
                       f"using {slug}-src")
        slug = f"{slug}-src"
    return [{
        "name": slug,
        "display_name": repo_name,
        "path": ".",
        "file_count": fc,
        "has_descriptor": has_build_descriptor(repo_path),
        "synthetic_root": True,
    }]


# ---- tier + plan -----------------------------------------------------------


def classify_tier(file_count: int,
                  thresholds: dict = TIER_THRESHOLDS) -> str:
    if file_count < thresholds["skip_below"]:
        return "skip"
    if file_count < thresholds["small_below"]:
        return "small"
    if file_count < thresholds["medium_below"]:
        return "medium"
    return "large"


_ALLOWED_EVAL = {"max": max, "min": min, "abs": abs, "round": round}


def eval_content_formula(expr: str, file_count: int) -> int:
    """Restricted evaluator for user-editable formula strings.

    The expression namespace contains only: `f`, max, min, abs, round.
    Anything else raises NameError.
    """
    ns = dict(_ALLOWED_EVAL)
    ns["f"] = file_count
    return int(eval(expr, {"__builtins__": {}}, ns))


def plan_module(
    module: dict,
    content_formula: Optional[dict[str, str]] = None,
    synth_pages: Optional[dict[str, list[str]]] = None,
    thresholds: dict = TIER_THRESHOLDS,
) -> dict:
    """Annotate `module` in-place with tier + content/synth/index counts."""
    cf = content_formula if content_formula is not None else CONTENT_FORMULA_SRC
    sp = synth_pages if synth_pages is not None else SYNTH_PAGES
    fc = module["file_count"]
    tier = classify_tier(fc, thresholds)
    module["tier"] = tier
    if tier == "skip":
        module.update(content_pages=0, synth_pages=[],
                      index_page=0, pages_total=0, llm_calls_est=0)
        return module
    synth = list(sp[tier])
    if tier == "large":
        # Formula output = TOTAL budget for structure_deep.md (content + synth).
        total_budget = eval_content_formula(cf["large"], fc)
        content = total_budget - len(synth)
        pages_total = total_budget + 1  # + mechanical index
    else:
        content = eval_content_formula(cf[tier], fc)
        pages_total = content + len(synth) + 1
    llm = (content * LLM_CALLS_PER_CONTENT_PAGE
           + len(synth) * LLM_CALLS_PER_SYNTH_PAGE)
    module.update(content_pages=content, synth_pages=synth, index_page=1,
                  pages_total=pages_total, llm_calls_est=llm)
    return module


def plan_all(modules: list[dict], **kw) -> list[dict]:
    for m in modules:
        plan_module(m, **kw)
    return modules


# ---- generation.yaml I/O ---------------------------------------------------


def repo_key(owner: str, repo: str, repo_type: str = "local",
             language: str = "en") -> str:
    return f"{repo_type}__{owner}__{repo}__{language}"


def wiki_root(prelude_root: Path, key: str) -> Path:
    return prelude_root / "wikicache" / key


def _default_generation_plan(
    *, owner: str, repo: str, repo_type: str, repo_path: Path, language: str,
    branch: Optional[str] = None,
) -> dict:
    """Produce the 'plan' half of generation.yaml from built-in defaults."""
    plan = {
        "init": {
            "owner": owner,
            "repo": repo,
            "repo_type": repo_type,
            "repo_path": str(repo_path),
            "language": language,
        },
        "discovery": {
            "module_min_files": MIN_FILES_FOR_MODULE,
            "top_level_excludes": list(TOP_LEVEL_EXCLUDES),
            "nested_excludes": list(NESTED_EXCLUDES),
            # If set (non-empty), only these modules generate. Matched
            # case-insensitively against directory names. Useful for
            # scoped reruns; leave empty for whole-repo generation.
            "include": [],
        },
        "tiers": {f"{k}_files": v for k, v in TIER_THRESHOLDS.items()},
        "content_pages": dict(CONTENT_FORMULA_SRC),
        "synth_pages": {k: list(v) for k, v in SYNTH_PAGES.items()},
        "budget": {
            "max_total_pages": 150,
            "max_concurrency": 2,
            "require_confirm": True,
        },
    }
    if branch:
        plan["init"]["branch"] = branch
    return plan


def load_generation_yaml(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    with path.open() as f:
        return yaml.safe_load(f)


def write_generation_yaml(path: Path, plan: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        yaml.safe_dump(plan, f, sort_keys=False, default_flow_style=False)


def ensure_generation_yaml(
    prelude_root: Path, *, owner: str, repo: str, repo_type: str,
    repo_path: Path, language: str, branch: Optional[str] = None,
) -> tuple[Path, dict]:
    """Load or create generation.yaml for a repo. Returns (path, plan).

    If a file already exists, its user-edited fields are preserved and
    the returned plan is what's on disk. Callers then refresh the
    `record` section with fresh discovery output.
    """
    key = repo_key(owner, repo, repo_type, language)
    path = wiki_root(prelude_root, key) / "generation.yaml"
    existing = load_generation_yaml(path)
    if existing is not None:
        return path, existing
    plan = _default_generation_plan(
        owner=owner, repo=repo, repo_type=repo_type,
        repo_path=repo_path, language=language, branch=branch,
    )
    # Use the safe helper so concurrent requests don't race on the initial create.
    from api import wiki_storage as _ws
    _ws.update_generation_yaml_safe(str(path.parent), plan)
    return path, plan


# ---- mechanical index renderer --------------------------------------------


def _strip_fenced_blocks(text: str) -> str:
    """Markdown-aware fence stripper (codex R0 review): line-based state
    machine handling backtick AND tilde fences, fence lengths ≥3 (a longer
    closer closes a shorter opener per CommonMark), and an unterminated
    fence swallowing the rest of the file."""
    out: list[str] = []
    fence_char = ""
    fence_len = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        m = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence_char:
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                fence_char = ""          # closing fence — swallow it
            continue                     # inside a fence — drop the line
        if m:
            fence_char = m.group(1)[0]
            fence_len = len(m.group(1))
            continue                     # opening fence — drop it
        out.append(line)
    return "\n".join(out)


def _pick_readme_intro(module_abs_path: Path, max_chars: int = 400) -> str:
    for name in ("README.md", "README.rst", "README.txt", "README"):
        rp = module_abs_path / name
        if rp.is_file():
            try:
                text = rp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # Strip fenced blocks FIRST (incl. an unterminated tail): a
            # README whose closing fence sits after a blank line used to get
            # its opening fence + body picked as the "first paragraph",
            # leaking an unclosed fence that broke the whole atlas render
            # from that module on (live: a module README whose SQL setup block leaked).
            text = _strip_fenced_blocks(text)
            paras = [p.strip() for p in text.split("\n\n") if p.strip()]
            for p in paras:
                if p.startswith("#") or "```" in p or "~~~" in p:
                    continue
                return p[:max_chars]
            break
    return "(no README found)"


def _read_module_manifest(module_wiki_dir: Path) -> Optional[dict]:
    """Load <module_wiki_dir>/manifest.json if present. Used to enumerate
    the real page titles for the mechanical index instead of printing a
    'see the manifest' stub."""
    path = module_wiki_dir / "manifest.json"
    if not path.is_file():
        return None
    try:
        import json
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def render_mechanical_index(
    module: dict, module_abs_path: Path,
    *,
    module_wiki_dir: Optional[Path] = None,
    repo_display_name: Optional[str] = None,
) -> str:
    """Produce the module's index.md content. Zero LLM.

    Inputs:
      - module:             a plan_module()-annotated dict
      - module_abs_path:    absolute path to the module's source on disk
      - module_wiki_dir:    path to <wikicache>/.../modules/<name>/ — if the
                            manifest.json has already been written there, we
                            list the actual page titles. Otherwise we fall
                            back to showing planned counts.
      - repo_display_name:  label for the back-link
    """
    lines: list[str] = []
    display = module.get("display_name", module.get("name", "Module"))
    lines.append(f"# {display}")
    lines.append("")
    lines.append(f"*{module['tier'].title()}-tier module — "
                 f"{module['file_count']} source files.*")
    lines.append("")
    intro = _pick_readme_intro(module_abs_path)
    # Belt: an intro carrying fence markers would break every downstream
    # embed (atlas inlining) — drop it rather than risk an unclosed fence.
    if intro and intro != "(no README found)" and "```" not in intro \
            and "~~~" not in intro:
        lines.append(intro)
        lines.append("")

    # Real page listing — prefer actual manifest over planned counts
    manifest = _read_module_manifest(module_wiki_dir) if module_wiki_dir else None
    pages_from_manifest = None
    if manifest:
        pages_from_manifest = (manifest.get("wiki_structure") or {}).get("pages", [])

    if module.get("synth_pages"):
        lines.append("## Overview")
        lines.append("")
        for slug in module["synth_pages"]:
            # slug is a hyphen-separated page id; turn it into a readable label
            label = " ".join(w.capitalize() for w in slug.split("-"))
            lines.append(f"- [{label}](./{slug}.md)")
        lines.append("")

    if pages_from_manifest:
        synth_slugs = set(module.get("synth_pages") or [])
        content_pages = [p for p in pages_from_manifest if p.get("id", "") not in synth_slugs]
        if content_pages:
            lines.append("## Pages")
            lines.append("")
            for p in content_pages:
                pid = p.get("id", "")
                title = p.get("title", pid or "Untitled")
                desc = (p.get("description") or "").strip().replace("\n", " ")
                if desc:
                    lines.append(f"- [{title}](./{pid}.md) — {desc}")
                else:
                    lines.append(f"- [{title}](./{pid}.md)")
            lines.append("")
    elif module.get("content_pages", 0):
        # Manifest not yet written — fall back to the planned count
        lines.append("## Pages")
        lines.append("")
        lines.append(f"_{module['content_pages']} page(s) planned — see manifest.json once generated._")
        lines.append("")

    if repo_display_name:
        # From modules/<name>/pages/index.md, the repo root index is 3 levels up
        lines.append(f"[← back to {repo_display_name}](../../../pages/index.md)")
    return "\n".join(lines) + "\n"


# ---- legacy guidance migration --------------------------------------------


def migrate_legacy_guidance(
    prelude_root: Path, dry_run: bool = True,
) -> list[tuple[Path, Path]]:
    """Move files from ~/.prelude/guidance/<type>__<owner>__<repo>.md into
    the corresponding wiki's repo root as guidance.md.

    Returns a list of (src, dest) tuples (regardless of dry_run).
    The caller is responsible for actually executing the moves if dry_run=False.
    """
    old_dir = prelude_root / "guidance"
    moves: list[tuple[Path, Path]] = []
    if not old_dir.is_dir():
        return moves
    for src in sorted(old_dir.glob("*.md")):
        # Filename is "<type>__<owner>__<repo>.md" — reconstruct the wiki key
        # assuming language=en. (If we ever ship multi-language, extend.)
        stem = src.stem
        key = f"{stem}__en"
        dest = wiki_root(prelude_root, key) / "guidance.md"
        moves.append((src, dest))
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                # Don't clobber a user-edited new file.
                continue
            src.replace(dest)
    return moves

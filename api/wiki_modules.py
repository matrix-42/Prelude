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

import os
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

SYNTH_PAGES = {
    "small":  [],
    "medium": ["arch_overview_condensed"],
    "large":  ["arch_overview", "api_reference",
               "business_flows", "data_aggregation"],
}

MIN_FILES_FOR_MODULE = 5

# Rough call estimates (used only for preview; record.totals is populated
# from real generator telemetry at runtime).
LLM_CALLS_PER_CONTENT_PAGE = 4   # round 1-4
LLM_CALLS_PER_SYNTH_PAGE = 1
LLM_CALLS_REPO_LANDING = 2        # structure + compose
LLM_CALL_COST_USD = 0.04          # calibrated avg


# ---- discovery -------------------------------------------------------------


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
) -> list[dict]:
    """Scan repo_path's direct children and return module descriptors.

    A directory is a module iff it has a build descriptor OR at least
    min_files source files (recursive, pruning nested_excludes).
    """
    tle = top_level_excludes if top_level_excludes is not None else TOP_LEVEL_EXCLUDES
    ne = nested_excludes if nested_excludes is not None else NESTED_EXCLUDES
    modules = []
    for child in sorted(repo_path.iterdir()):
        if not child.is_dir() or child.name.startswith("."):
            continue
        if child.name in tle or child.name in ne:
            continue
        fc = count_source_files(child, ne)
        hd = has_build_descriptor(child)
        if fc < min_files and not hd:
            continue
        modules.append({
            "name": child.name.lower(),
            "display_name": child.name,
            "path": child.name,
            "file_count": fc,
            "has_descriptor": hd,
        })
    return modules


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
    write_generation_yaml(path, plan)
    return path, plan


# ---- mechanical index renderer --------------------------------------------


def _pick_readme_intro(module_abs_path: Path, max_chars: int = 400) -> str:
    for name in ("README.md", "README.rst", "README.txt", "README"):
        rp = module_abs_path / name
        if rp.is_file():
            try:
                text = rp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # First non-heading paragraph
            paras = [p.strip() for p in text.split("\n\n") if p.strip()]
            for p in paras:
                if p.startswith("#"):
                    continue
                return p[:max_chars]
            break
    return "(no README found)"


def _top_level_packages(module_abs_path: Path, depth: int = 2,
                       max_entries: int = 40) -> list[str]:
    """Return a sorted list of package-like directories relative to the module,
    pruning nested_excludes."""
    out = []
    root = module_abs_path
    base_parts = len(root.parts)
    for dirpath, dirnames, _ in os.walk(root):
        dp = Path(dirpath)
        rel_depth = len(dp.parts) - base_parts
        if rel_depth >= depth:
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".") and d not in NESTED_EXCLUDES]
        if rel_depth > 0:
            out.append("/".join(dp.relative_to(root).parts))
        if len(out) >= max_entries:
            break
    return sorted(out)[:max_entries]


def render_mechanical_index(
    module: dict, module_abs_path: Path,
    repo_display_name: Optional[str] = None,
) -> str:
    """Produce the module's index.md content. Zero LLM. Pure Python.

    Inputs:
      - module: a plan_module()-annotated dict
      - module_abs_path: absolute path to the module on disk
      - repo_display_name: used in the "back to repo" link label
    """
    lines: list[str] = []
    display = module.get("display_name", module.get("name", "Module"))
    lines.append(f"# {display}")
    lines.append("")
    lines.append(f"*{module['tier'].title()}-tier module — "
                 f"{module['file_count']} source files.*")
    lines.append("")
    intro = _pick_readme_intro(module_abs_path)
    lines.append(intro)
    lines.append("")

    if module.get("synth_pages"):
        lines.append("## Overview pages")
        lines.append("")
        for name in module["synth_pages"]:
            slug = name.replace("_", "-")
            lines.append(f"- [{name.replace('_', ' ').title()}](./{slug}.md)")
        lines.append("")

    content = module.get("content_pages", 0)
    if content:
        lines.append("## Content pages")
        lines.append("")
        lines.append(f"_{content} per-topic page(s); see the manifest for titles._")
        lines.append("")

    packages = _top_level_packages(module_abs_path)
    if packages:
        lines.append("## Top-level packages")
        lines.append("")
        for p in packages:
            lines.append(f"- `{p}`")
        lines.append("")

    if repo_display_name:
        lines.append(f"[← back to {repo_display_name}](../../index.md)")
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

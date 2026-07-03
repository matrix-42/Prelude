"""
Backend-driven wiki generation engine — orchestration only.

Job lifecycle:
  POST /api/wiki/generate  → start_generation() → returns job_id
  GET  /api/wiki/status/{job_id} → get_job_status()
  DELETE /api/wiki/jobs/{job_id} → cancel_job()

Pipeline phases (in run_wiki_generation):
  Phase 1: Code analysis (programmatic)         → wiki_analysis.analyze_codebase()
  Phase 2: Cross-module callgraph (programmatic) → wiki_analysis.analyze_callgraph()
  Phase 3: Wiki structure planning (1 LLM)       → wiki_llm.call_llm() + wiki_analysis.parse_wiki_structure_xml()
  Phase 4: Per-page generation (4 LLM per page)  → wiki_llm.deep_generate_page()
  Phase 5: Cross-reference synthesis (4 LLM)     → wiki_llm.generate_cross_references()
  Phase 6: Revision pass (2 LLM per page)        → wiki_llm._revise_all_pages()
  Postprocess: INDEX.md + cross-link backfill    → wiki_postprocess

All prompts live in api/wiki_prompts/*.md
All analysis helpers live in api/wiki_analysis.py
All LLM calling logic lives in api/wiki_llm.py
All storage helpers live in api/wiki_storage.py
"""

import asyncio
import contextvars
import json
import logging
import os
import re
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Dict, Optional, Any
from urllib.parse import unquote

from pydantic import BaseModel


# Context flag: set to True by the multi-module orchestrator before it
# calls _generate_single_repo for an inner module. Read by
# run_wiki_generation to suppress recursive multi-module dispatch — a
# module's sub-directories are treated as folders/packages, not as
# their own nested wikis. Multi-module is single-layer by design.
INSIDE_MULTI_MODULE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "INSIDE_MULTI_MODULE", default=False
)

from api import wiki_storage
from api import wiki_prompts
from api.job_model import RateLimitError, RetryableError, normalize_subfolder
from api.wiki_analysis import (
    analyze_codebase,
    fetch_local_repo_structure,
    parse_wiki_structure_xml,
)
from api.wiki_llm import (
    call_llm,
    deep_generate_page,
    generate_cross_references,
    get_language_name,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

class JobStatus(str, Enum):
    PENDING = "pending"
    FETCHING_REPO = "fetching_repo"
    EMBEDDING = "embedding"
    DETERMINING_STRUCTURE = "determining_structure"
    GENERATING_PAGES = "generating_pages"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class PageStatus(BaseModel):
    page_id: str
    title: str
    status: str = "pending"  # pending, generating, completed, failed
    content: Optional[str] = None
    error: Optional[str] = None


class WikiGenerateRequest(BaseModel):
    owner: str
    repo: str
    repo_type: str  # github, gitlab, bitbucket, local
    repo_url: Optional[str] = None
    local_path: Optional[str] = None
    token: Optional[str] = None
    branch: Optional[str] = None  # clone this branch; None = remote default
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). "" = whole repo (default,
    # byte-identical to today). A non-empty value roots the wiki at <clone>/<sub>
    # and folds into the identity (scope_id) → a distinct, coexisting wiki.
    subfolder: str = ""
    provider: str = "claude-code-subscription"
    model: Optional[str] = None
    language: str = "en"
    # Tier is NOT accepted from callers — backend always computes it from file count.
    # This field exists only so the orchestrator can read the computed value back after
    # start_generation() returns.  Any value set here is overridden.
    tier: str = "large"
    # Optional page-count budget hint for the structure prompt (e.g. "6-8").
    # Intended for the multi-module orchestrator (internal use only — never from frontend).
    page_count: Optional[str] = None
    excluded_dirs: Optional[str] = None
    excluded_files: Optional[str] = None
    included_dirs: Optional[str] = None
    included_files: Optional[str] = None
    custom_guidance: Optional[str] = None  # UI override for .prelude/guidance.md
    custom_guidance_save: bool = False  # if True, persist custom_guidance to the file
    force_rebuild: bool = False  # wipe all artifacts before generating (set by UI "Regenerate")


class WikiJob(BaseModel):
    job_id: str
    status: JobStatus = JobStatus.PENDING
    owner: str
    repo: str
    repo_type: str
    repo_url: Optional[str] = None
    local_path: Optional[str] = None
    provider: str = "claude-code-subscription"
    model: Optional[str] = None
    language: str = "en"
    branch: Optional[str] = None  # canonical resolved branch (Phase 3 identity)
    subfolder: str = ""  # subfolder scope (part of identity); "" = whole repo
    tier: str = "large"
    created_at: float = 0.0
    updated_at: float = 0.0
    wiki_structure: Optional[Dict[str, Any]] = None
    pages: Dict[str, PageStatus] = {}
    error: Optional[str] = None
    progress_pct: float = 0.0
    pages_total: int = 0
    pages_completed: int = 0
    current_step: str = ""
    guidance: str = ""  # Repo-specific guidance, appended to every LLM prompt
    guidance_used: Optional[str] = None  # Frozen snapshot persisted in manifest for later display
    git_info: Optional[Dict[str, Any]] = None  # Captured at Phase 1; None if not a git repo


# ---------------------------------------------------------------------------
# Job store (in-memory)
# ---------------------------------------------------------------------------

_jobs: Dict[str, WikiJob] = {}
_job_tasks: Dict[str, asyncio.Task] = {}
_lock = asyncio.Lock()

MAX_CONCURRENT_PAGES = 3
MAX_FILE_TREE_CHARS = 80_000
MAX_README_CHARS = 20_000


# ---------------------------------------------------------------------------
# Storage helpers (thin wrappers for wiki_storage)
# ---------------------------------------------------------------------------

def _save_manifest(job: WikiJob, request: Optional[WikiGenerateRequest] = None):
    """Write the wiki structure manifest to disk."""
    if not job.wiki_structure:
        return
    file_filters = None
    if request:
        file_filters = {
            "excluded_dirs": request.excluded_dirs,
            "excluded_files": request.excluded_files,
            "included_dirs": request.included_dirs,
            "included_files": request.included_files,
        }
    try:
        wiki_storage.save_manifest(
            job.owner, job.repo, job.repo_type, job.language,
            wiki_structure=job.wiki_structure,
            repo_info={
                "owner": job.owner, "repo": job.repo, "type": job.repo_type,
                "localPath": job.local_path, "repoUrl": job.repo_url,
            },
            provider=job.provider,
            model=job.model,
            git=job.git_info,
            guidance_used=job.guidance_used,
            file_filters=file_filters,
            branch=getattr(job, "branch", None),
            subfolder=getattr(job, "subfolder", ""),
            tier=getattr(job, "tier", None),
        )
    except Exception as e:
        logger.error(f"Failed to save manifest: {e}")
    # Write git info + stale defaults into generation.yaml for this module's
    # sub-wiki (called with INSIDE_MULTI_MODULE=True by the orchestrator).
    try:
        storage_dir = wiki_storage.get_storage_dir(
            job.owner, job.repo, job.repo_type, job.language,
            getattr(job, "branch", None), getattr(job, "subfolder", ""),
        )
        wiki_storage.update_generation_yaml_safe(
            storage_dir,
            updates={"git": job.git_info or {}},
            defaults={"stale_update_state": {
                "last_run_commit": None,
                "pending_pages": [],
                "last_run_at": None,
            }},
        )
    except Exception as e:
        logger.error(f"Failed to write generation.yaml for module wiki: {e}")


# Guard against degraded LLM responses (e.g. "Permission needed to write to…"
# stubs). Floors are per-tier: large pages routinely exceed 20 KB; small/medium
# pages on minimal repos can legitimately be 1-2 KB.
_MIN_PAGE_CHARS_BY_TIER: dict[str, int] = {
    "large": 3000,
    "medium": 800,
    "small": 400,
}
MIN_PAGE_CHARS = 3000  # kept for the resume-check path (large-tier default)


async def _gather_pages(tasks):
    """gather() for per-page generation tasks that must not lose pages.

    Plain `asyncio.gather(*tasks)` raises on the FIRST failing task and
    leaves the siblings running unawaited — they would keep calling the LLM
    while the job transitions to RATE_LIMITED, and a later resume would run
    in parallel with the zombies. With return_exceptions=True every task
    finishes (under a limit storm the rest fail fast with RateLimitError and
    reset their pages to pending); then the first recoverable error is
    re-raised so the job pauses instead of completing with holes.

    Outer cancellation still propagates: cancelling the awaiting task
    cancels the children and raises CancelledError out of gather().
    """
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for r in results:
        if isinstance(r, (RateLimitError, RetryableError)):
            raise r
    for r in results:
        # Nothing else should escape per-page containment; be loud if it does
        # (includes a child's CancelledError, which is BaseException).
        if isinstance(r, BaseException):
            raise r
    return results


_LLM_PREAMBLE_PATTERNS = (
    "now i have", "now that i have", "i have all",
    # Live findings 2026-07-03 (gui/nacos synthesis pages):
    "i have enough", "i have sufficient", "now i'll",
    "let me generate", "let me compose", "let me draft", "let me write",
    "let me now",
    "i'll generate", "i will generate", "i'll write", "i will write",
    # "here is/here's the <anything>" — complete/revised/enhanced/generated…
    "here is the", "here's the",
    "based on my", "based on the",
    "looking at the",
)


def _strip_wrapper_fence(content: str) -> str:
    """Drop a whole-page ```/```markdown wrapper fence (live finding: the
    repo landing arch-overview shipped with a leading ```markdown line).
    Discriminator: wrapper openers are BARE ``` or ```markdown — a page
    legitimately starting with a code block opens ```java/```mermaid/….
    Requires the matching trailing fence and a real heading inside."""
    lines = content.strip().split("\n")
    if len(lines) >= 3 and lines[0].strip() in ("```", "```markdown", "```md"):
        end = len(lines) - 1
        while end > 0 and not lines[end].strip():
            end -= 1
        if lines[end].strip() == "```":
            inner = "\n".join(lines[1:end]).strip()
            if re.search(r"^#\s+\S", inner, re.MULTILINE):
                return inner + "\n"
    return content


def _strip_llm_preamble(content: str) -> str:
    """The claude-code-subscription subprocess occasionally emits a line
    or two of scratch-thinking (e.g. "Now I have all the source files.
    Let me generate the comprehensive wiki page.") BEFORE the actual
    page body. We detect the first meaningful anchor — either the
    first `# ` heading or an opening `<details>` block — and drop
    anything before it that looks like narration.

    Safe-by-default: if no anchor is found, returns content unchanged.
    """
    content = _strip_wrapper_fence(content)
    stripped = content.lstrip()
    # Find earliest of: first `# ` H1, first `<details>` block
    anchor_markers: list[int] = []
    for m in re.finditer(r"^#\s+\S", stripped, re.MULTILINE):
        anchor_markers.append(m.start())
        break
    for m in re.finditer(r"^<details", stripped, re.MULTILINE):
        anchor_markers.append(m.start())
        break
    if not anchor_markers:
        return content
    anchor = min(anchor_markers)
    if anchor == 0:
        return content  # already clean
    # Check that what precedes the anchor is narration — only drop if so
    preamble = stripped[:anchor].strip().lower()
    if any(p in preamble for p in _LLM_PREAMBLE_PATTERNS):
        return stripped[anchor:]
    return content


def _save_page_md(job: WikiJob, page_id: str, content: str):
    """Write a single page's markdown to disk. Rejects stubs below the tier floor."""
    content = _strip_llm_preamble(content)
    floor = _MIN_PAGE_CHARS_BY_TIER.get(job.tier, MIN_PAGE_CHARS)
    if len(content) < floor:
        logger.warning(
            f"[{job.job_id}] Refusing to save stub page {page_id!r} "
            f"({len(content)} chars < {floor} floor for tier={job.tier!r}). "
            f"Marking as failed so resume will regenerate. Content head: "
            f"{content[:200]!r}"
        )
        if page_id in job.pages:
            job.pages[page_id].status = "failed"
            job.pages[page_id].content = ""
            job.pages[page_id].error = f"stub response ({len(content)} chars)"
        raise ValueError(f"page {page_id} below size floor")
    try:
        wiki_storage.save_page(
            job.owner, job.repo, job.repo_type, job.language,
            page_id=page_id, content=content,
            branch=getattr(job, "branch", None),
            subfolder=getattr(job, "subfolder", ""),
        )
    except Exception as e:
        # Re-raise: a swallowed write failure here lets every caller record
        # the page as completed while nothing landed on disk (codex round-2).
        # All call sites have per-page containment; disk problems surface as
        # failed pages that the completion audit retries.
        logger.error(f"Failed to save page {page_id}: {e}")
        raise


# ---------------------------------------------------------------------------
# Main generation pipeline
# ---------------------------------------------------------------------------

async def run_wiki_generation(job_id: str, request: WikiGenerateRequest):
    """Run the full wiki generation pipeline as a background task."""
    job = _jobs[job_id]

    try:
        # ---- Phase 1: Fetch repo structure ----
        job.status = JobStatus.FETCHING_REPO
        job.current_step = "Fetching repository structure"
        job.updated_at = time.time()
        logger.info(f"[{job_id}] Fetching repo structure")

        repo_path = request.local_path or request.repo_url
        if not repo_path:
            raise ValueError("No repo_url or local_path provided")

        # Resolve guidance for this wiki IDENTITY (UI override wins, else stored
        # file). Guidance is keyed per (repo, branch, subfolder), not repo-level,
        # so branch/subfolder MUST be threaded through (docs/SUBFOLDER_WIKI §8).
        # For a whole-repo wiki (subfolder=="") with branch set, the identity
        # path uses scope_id(branch,"")==branch_id(branch) — a new path vs the
        # legacy file — but read_guidance_file's whole-repo legacy fallback keeps
        # existing repo-level guidance resolving, so generation output is
        # unaffected; custom_guidance_save now persists per-identity.
        from api.wiki_guidance import resolve_guidance, write_guidance_file
        guidance_text = resolve_guidance(
            request.custom_guidance, request.repo_type, request.owner, request.repo,
            branch=request.branch, subfolder=request.subfolder,
        )
        if request.custom_guidance and request.custom_guidance_save:
            try:
                saved = write_guidance_file(
                    request.repo_type, request.owner, request.repo, request.custom_guidance,
                    branch=request.branch, subfolder=request.subfolder,
                )
                logger.info(f"[{job_id}] Guidance persisted to {saved}")
            except Exception as e:
                logger.warning(f"[{job_id}] Failed to persist guidance: {e}")
        logger.info(
            f"[{job_id}] Guidance: {len(guidance_text)} chars "
            f"({'UI override' if request.custom_guidance else 'file' if guidance_text else 'none'})"
        )
        job.guidance = guidance_text
        # Freeze the guidance that was actually used, so the manifest keeps it
        # even if the user later edits .prelude/guidance.md.
        job.guidance_used = guidance_text or None
        # NOTE: guidance_used is persisted to the wiki's generation.yaml LATER,
        # AFTER the subfolder scope is validated — writing it here (before the
        # clone + scope existence/symlink check) would create an orphan
        # generation.yaml for an invalid scope (Codex). See the scoping block.

        # Capture git metadata for display on the generated context.
        # Soft mode: a dirty working tree does not block; it just gets flagged.
        from api.git_info import capture_git_info
        # For local repos use local_path; for cloned repos (github/gitlab/…)
        # use the clone directory (save_repo_dir, set just below if needed).
        _git_capture_path = request.local_path if request.repo_type == "local" else None
        job.git_info = capture_git_info(_git_capture_path) if _git_capture_path else None

        # Parse excluded_dirs (newline-separated) so it can exclude directories
        # from Phase 1 file-tree + code analysis, not just Phase 2 RAG.
        ph1_excluded_dirs = (
            [unquote(d) for d in request.excluded_dirs.split('\n') if d.strip()]
            if request.excluded_dirs else None
        )
        if ph1_excluded_dirs:
            logger.info(f"[{job_id}] Excluded dirs (Phase 1): {ph1_excluded_dirs}")

        # File-level filters (included_files / excluded_files). URL-decode each
        # pattern the same way dir filters are, then build one FileFilter applied
        # consistently to the file-tree scan + code analysis (and downstream to
        # collect_package_files via the filtered packages_data).
        from api.wiki_file_filters import FileFilter
        from urllib.parse import unquote as _uq
        _incl_files = "\n".join(_uq(x) for x in (request.included_files or "").split("\n"))
        _excl_files = "\n".join(_uq(x) for x in (request.excluded_files or "").split("\n"))
        ph1_file_filter = FileFilter(included_files=_incl_files, excluded_files=_excl_files)
        if ph1_file_filter.active:
            logger.info(f"[{job_id}] File filters (Phase 1): "
                        f"include={ph1_file_filter.includes} exclude={ph1_file_filter.excludes}")

        save_repo_dir = repo_path
        if request.repo_type != "local":
            # github / gitlab / bitbucket — clone (or reuse cache) into
            # ~/.prelude/clones/<repo_type>__<owner>__<repo>/, then treat
            # it like a local path for the rest of the pipeline.
            from api.wiki_fetch import ensure_repo_local
            cloned = ensure_repo_local(
                repo_url=request.repo_url,
                repo_type=request.repo_type,
                owner=request.owner,
                repo=request.repo,
                access_token=request.token,
                branch=request.branch or None,
            )
            save_repo_dir = str(cloned)
            repo_path = save_repo_dir
            logger.info(f"[{job_id}] Using cloned repo at {repo_path}")
            # Capture git info from the clone now that the path is known. Git
            # always runs at the CLONE ROOT (repo_path), never scope_root.
            if not job.git_info:
                job.git_info = capture_git_info(repo_path)

        # ---- Subfolder scoping (docs/SUBFOLDER_WIKI_DESIGN.md §8) ----
        # repo_path is now the CLONE ROOT (= git root). The generation/analysis
        # root is scope_root = clone_root + normalized subfolder. When the
        # subfolder is "" (the default), scope_root == clone_root → byte-
        # identical to today (no behavioral change). A non-empty subfolder
        # roots discovery/analysis/structure at <clone>/<subfolder> so the
        # subfolder's own full multi-module structure is discovered, while git
        # (capture_git_info above, and STALE_UPDATE later) stays at clone_root.
        clone_root = repo_path
        _norm_sub = normalize_subfolder(request.subfolder)
        scope_root = os.path.join(clone_root, _norm_sub) if _norm_sub else clone_root
        if _norm_sub:
            if not os.path.isdir(scope_root):
                raise ValueError(
                    f"subfolder {request.subfolder!r} does not exist in the repo "
                    f"(resolved to {scope_root!r})"
                )
            # Symlink containment: normalize_subfolder already rejects
            # '..'/absolute/drive paths, but an IN-REPO symlink can still point
            # outside the clone. Resolve realpaths and require scope_root to be
            # inside (or equal to) clone_root, else reject. Use commonpath so a
            # clone_root of '/' doesn't false-reject every child (Codex).
            _real_clone = os.path.realpath(clone_root)
            _real_scope = os.path.realpath(scope_root)
            try:
                _contained = os.path.commonpath([_real_scope, _real_clone]) == _real_clone
            except ValueError:
                _contained = False  # different drives / mixed abs+rel
            if not _contained:
                raise ValueError(
                    f"subfolder {request.subfolder!r} escapes the repo via a "
                    f"symlink (resolves to {_real_scope!r} outside {_real_clone!r})"
                )
            logger.info(f"[{job_id}] Subfolder scope: {_norm_sub!r} → scope_root={scope_root}")
        # save_repo_dir is the analysis root (large tier uses it for Grep/Read
        # tool access); it must follow scope_root so analysis is scoped too.
        save_repo_dir = scope_root

        # Now that scope_root is validated, persist the frozen guidance_used at
        # the REPO/run level (generation.yaml). Done here (post-validation) so an
        # invalid scope never leaves an orphan generation.yaml (Codex).
        try:
            _sd = wiki_storage.get_storage_dir(
                request.owner, request.repo, request.repo_type,
                request.language, request.branch, request.subfolder)
            wiki_storage.update_generation_yaml_safe(
                _sd, {"guidance_used": job.guidance_used})
        except Exception as _e:
            logger.debug(f"[{job_id}] could not persist guidance_used to generation.yaml: {_e}")

        # Persist the two roots + the normalized subfolder into generation.yaml
        # init so STALE_UPDATE (git at clone_root) and the agentic LLM
        # (cwd=scope_root) both resolve, and subfolder_for_key can recover the
        # scope. CRITICAL no-op contract: for a WHOLE-REPO wiki (subfolder=="")
        # we write NOTHING new here — the existing _default_generation_plan path
        # (run by the orchestrator) is the sole init writer, so generation.yaml
        # stays byte-identical to today and carries no new empty `subfolder`/
        # `clone_root`/`scope_root` keys. Only a SCOPED wiki gets these fields.
        if _norm_sub:
            try:
                _scope_sd = wiki_storage.get_storage_dir(
                    request.owner, request.repo, request.repo_type,
                    request.language, request.branch, request.subfolder)
                wiki_storage.update_generation_yaml_safe(
                    _scope_sd,
                    updates={"init": {
                        "owner": request.owner, "repo": request.repo,
                        "repo_type": request.repo_type, "language": request.language,
                        "branch": request.branch,
                        "subfolder": _norm_sub,
                        "clone_root": clone_root,
                        "scope_root": scope_root,
                        "repo_path": scope_root,
                    }},
                )
            except Exception as _e:
                logger.debug(f"[{job_id}] could not persist scope init to generation.yaml: {_e}")

        file_tree, readme = fetch_local_repo_structure(
            scope_root, excluded_dirs=ph1_excluded_dirs, file_filter=ph1_file_filter)

        # All repos route through the multi-module orchestrator. Inner calls
        # (INSIDE_MULTI_MODULE=True, i.e. the orchestrator calling back for a
        # single module) skip discovery and fall through to the single-repo
        # generation path below.
        if not INSIDE_MULTI_MODULE.get():
            from api.wiki_modules import (
                discover_modules as _discover_modules,
                ensure_modules as _ensure_modules,
            )
            include_list = (
                # Honor user-supplied `included_dirs` at the module-discovery
                # boundary. Without this, runs walk every qualifying child dir
                # regardless of the user's scope. User-reported (2026-04-29):
                # included_dirs="captive-portal\ndevice-support" was being
                # dropped and the run went to "Module common (4445 files)".
                [unquote(d) for d in request.included_dirs.split('\n') if d.strip()]
                if request.included_dirs else None
            )
            # Discovery + module paths root at scope_root (= clone_root when
            # subfolder==""). A subfolder that is itself multi-module thus
            # yields its CHILD modules (full multi-module), exactly like
            # onboarding that folder standalone.
            _modules = _discover_modules(
                Path(scope_root),
                top_level_excludes=(
                    [unquote(d) for d in request.excluded_dirs.split('\n') if d.strip()]
                    if request.excluded_dirs else None
                ),
                include=include_list,
            )
            _modules = _ensure_modules(
                Path(scope_root), _modules, request.repo, include=include_list
            )
            logger.info(
                f"[{job_id}] Routing to orchestrator: "
                f"{[m['display_name'] for m in _modules]}"
            )
            job.status = JobStatus.GENERATING_PAGES
            job.current_step = "Multi-module generation"
            from api.wiki_orchestrator import run_multi_module_wiki
            # Pass scope_root as the orchestrator's repo_path: module sub-paths
            # (Path(repo_path)/module["path"]) and the generation-root metadata
            # are scope-relative. Git metadata (git_info) was captured at the
            # clone root and is passed separately.
            await run_multi_module_wiki(job_id, job, request, scope_root, _modules,
                                        git_info=job.git_info)
            # Persist file_filters into the parent manifest so Regenerate
            # Context modal can restore them on next page load.
            wiki_storage.patch_manifest_file_filters(
                job.owner, job.repo, job.repo_type, job.language,
                file_filters={
                    "excluded_dirs": request.excluded_dirs,
                    "excluded_files": request.excluded_files,
                    "included_dirs": request.included_dirs,
                    "included_files": request.included_files,
                },
                branch=getattr(job, "branch", None),
                subfolder=getattr(job, "subfolder", ""),
            )
            job.status = JobStatus.COMPLETED
            job.progress_pct = 1.0
            job.current_step = "Completed"
            job.updated_at = time.time()
            return

        # Backend always determines tier from source-file count.
        # Uses classify_tier() from wiki_modules (single source of truth).
        # "skip" is floored to "small" here — the caller explicitly requested
        # generation, so we always produce at least a 1-page overview.
        # Count only source-code files (exclude docs, lock files, configs,
        # assets) to avoid inflating the count for e.g. Node.js repos.
        _SOURCE_EXTS = {
            ".py", ".java", ".kt", ".scala", ".go", ".rs",
            ".ts", ".tsx", ".js", ".jsx",
            ".c", ".cpp", ".cc", ".h", ".hpp",
            ".cs", ".rb", ".php", ".swift",
            ".sh", ".bash",
        }
        _src_count = sum(
            1 for line in file_tree.splitlines()
            if any(line.rstrip().endswith(ext) for ext in _SOURCE_EXTS)
        )
        from api.wiki_modules import classify_tier as _classify_tier
        _natural_tier = _classify_tier(_src_count)
        if _natural_tier == "skip":
            _natural_tier = "small"  # user explicitly requested generation → always ≥ 1 page
        if request.tier != _natural_tier:
            logger.info(
                f"[{job_id}] Tier: {request.tier!r} → {_natural_tier!r} "
                f"({_src_count} source files)"
            )
            request = request.model_copy(update={"tier": _natural_tier})
            job.tier = _natural_tier

        if len(file_tree) > MAX_FILE_TREE_CHARS:
            file_tree = file_tree[:MAX_FILE_TREE_CHARS] + "\n... (file tree truncated)"
        if len(readme) > MAX_README_CHARS:
            readme = readme[:MAX_README_CHARS] + "\n... (readme truncated)"

        job.progress_pct = 0.05
        logger.info(f"[{job_id}] File tree: {len(file_tree)} chars, README: {len(readme)} chars")

        # Large-tier only: Phase 1 — Code Analysis + Callgraph
        analysis_report = ""
        packages_data = {}
        callgraph = {}
        if request.tier == "large":
            job.current_step = "Analyzing codebase"
            job.updated_at = time.time()
            logger.info(f"[{job_id}] Phase 1: Analyzing codebase")
            analysis_report, packages_data = await asyncio.to_thread(analyze_codebase, save_repo_dir, ph1_excluded_dirs, ph1_file_filter)
            logger.info(f"[{job_id}] Code analysis complete: {len(analysis_report)} chars, {len(packages_data)} packages")

            # Phase 2: Callgraph analysis
            from api.wiki_analysis import analyze_callgraph
            job.current_step = "Analyzing cross-module dependencies"
            callgraph = await asyncio.to_thread(analyze_callgraph, save_repo_dir, packages_data)
            logger.info(f"[{job_id}] Callgraph analysis complete: {len(callgraph)} packages with dependencies")
            job.progress_pct = 0.1

        # claude-code-subscription does its own retrieval via Grep/Read/Glob
        # against the target codebase — no separate embedding/RAG step needed.
        job.progress_pct = 0.3

        if job.status == JobStatus.CANCELLED:
            return

        # ---- Auto-resume: check storage for partial results ----
        resumed = False
        try:
            # Read manifest.json directly — NOT the synthesizing read_manifest()
            # which scans pages on disk and returns the wrong page count on resume.
            _manifest_path = wiki_storage.get_manifest_path(
                job.owner, job.repo, job.repo_type, job.language,
                getattr(job, "branch", None), getattr(job, "subfolder", ""),
            )
            manifest: Optional[Dict[str, Any]] = None
            if os.path.isfile(_manifest_path):
                try:
                    with open(_manifest_path, encoding="utf-8") as _mf:
                        manifest = json.load(_mf)
                except Exception as _me:
                    logger.warning(f"[{job_id}] Failed to read manifest.json: {_me}")
            if manifest and manifest.get("wiki_structure"):
                wiki_structure = manifest["wiki_structure"]
                total_pages = len(wiki_structure.get("pages", []))
                completed_count = 0
                if total_pages > 0:
                    job.wiki_structure = wiki_structure
                    job.pages_total = total_pages
                    for page in wiki_structure["pages"]:
                        pid = page["id"]
                        content = wiki_storage.read_page(
                            job.owner, job.repo, job.repo_type, job.language, pid,
                            getattr(job, "branch", None), getattr(job, "subfolder", ""),
                        )
                        if content and len(content) >= _MIN_PAGE_CHARS_BY_TIER.get(job.tier, MIN_PAGE_CHARS):
                            page["content"] = content
                            job.pages[pid] = PageStatus(
                                page_id=pid, title=page.get("title", pid),
                                status="completed", content=content,
                            )
                            completed_count += 1
                        else:
                            # Missing or stub — queue for regeneration.
                            if content:
                                logger.info(
                                    f"[{job_id}] Stub page on disk {pid!r} "
                                    f"({len(content)} chars); will regenerate."
                                )
                            job.pages[pid] = PageStatus(
                                page_id=pid, title=page.get("title", pid),
                                status="pending",
                            )
                    job.pages_completed = completed_count

                    # All Phase 4 pages in the manifest have content. That is
                    # NOT enough to declare "done" — Phase 5 synthesis pages
                    # (architecture-overview, api-reference, business-flows,
                    # data-aggregation-patterns) may still be missing, and
                    # Phase 6 revision may not have run. Let Phase 5 and
                    # Phase 6 handle their own idempotency (missing synthesis
                    # pages and absent revised.marker files, respectively).
                    if completed_count >= total_pages:
                        # Only the UNCONDITIONAL Phase 5 pages are owed
                        # (large tier): business-flows is gated on a
                        # non-empty callgraph and data-aggregation is
                        # best-effort — demanding them here forced complete
                        # wikis with a legitimately-absent flows page to
                        # re-enter Phase 5 on every resume. Mirrors
                        # wiki_storage.AUDIT_REQUIRED_SYNTHESIS.
                        required_synthesis = (
                            {"architecture-overview", "api-reference"}
                            if job.tier == "large" else set()
                        )
                        present_ids = {p["id"] for p in wiki_structure.get("pages", [])}
                        missing_synth = required_synthesis - present_ids
                        # Also check whether Phase 6 has touched every
                        # non-synthesis page (presence of revised.marker).
                        # Exclusion uses ALL synthesis ids (none of them get
                        # revise markers) — not just the owed subset above.
                        all_synthesis = {
                            "architecture-overview", "api-reference",
                            "business-flows", "data-aggregation-patterns",
                        }
                        unmarked = [
                            p["id"] for p in wiki_structure.get("pages", [])
                            if p["id"] not in all_synthesis
                            and not wiki_storage.has_revised_marker(
                                job.owner, job.repo, job.repo_type, job.language, p["id"],
                                getattr(job, "branch", None), getattr(job, "subfolder", ""),
                            )
                        ]
                        if not missing_synth and not unmarked:
                            logger.info(
                                f"[{job_id}] Storage fully complete "
                                f"({completed_count} pages, all synthesis + revise done). Done."
                            )
                            job.status = JobStatus.COMPLETED
                            job.progress_pct = 1.0
                            job.current_step = "Completed (from cache)"
                            job.updated_at = time.time()
                            return
                        logger.info(
                            f"[{job_id}] Phase 4 complete ({completed_count} pages), "
                            f"resuming into Phase 5/6. "
                            f"Missing synthesis: {sorted(missing_synth) or 'none'}. "
                            f"Pages without revise marker: {len(unmarked)}"
                        )
                        job.progress_pct = 0.9
                        resumed = True
                    elif completed_count > 0:
                        job.progress_pct = 0.3 + 0.6 * (completed_count / total_pages)
                        resumed = True
                        logger.info(f"[{job_id}] Resumed: {completed_count}/{total_pages} done, {total_pages - completed_count} remaining")
                    else:
                        resumed = True
                        logger.info(f"[{job_id}] Manifest exists, reusing structure with 0 pages done")
        except Exception as e:
            logger.warning(f"[{job_id}] Could not load storage for resume: {e}. Starting fresh.")

        if not resumed:
            # ---- Phase 3: Determine wiki structure ----
            job.status = JobStatus.DETERMINING_STRUCTURE
            job.current_step = "Determining wiki structure"
            job.updated_at = time.time()
            logger.info(f"[{job_id}] Determining wiki structure (tier={request.tier}, page_count={request.page_count!r})")

            if request.tier == "large" and analysis_report:
                pkg_count = analysis_report.count(" files |")
                target_pages = max(15, min(30, pkg_count + 2))
                default_budget = f"{target_pages - 2}-{target_pages}"
                effective_page_count = request.page_count or default_budget
                structure_template = wiki_prompts.load("structure_deep")
                structure_format = wiki_prompts.load("structure_format_comprehensive")
                structure_prompt = structure_template.format(
                    owner=request.owner, repo=request.repo,
                    analysis_report=analysis_report, readme=readme,
                    language_name=get_language_name(request.language),
                    structure_format=structure_format,
                    page_count=effective_page_count,
                )
            else:
                # small/medium tier — use the concise structure (no sections).
                # Defaults per docs/MULTI_MODULE_DESIGN.md §4 Rule A:
                #   small  → 1-2 pages
                #   medium → 6-8 pages (content; 1 synth added post-pipeline by orchestrator)
                default_budget = "1-2" if request.tier == "small" else "6-8"
                effective_page_count = request.page_count or default_budget
                wiki_type_label = "small" if request.tier == "small" else "medium"
                structure_template = wiki_prompts.load("structure")
                structure_format = wiki_prompts.load("structure_format_concise")
                structure_prompt = structure_template.format(
                    owner=request.owner, repo=request.repo,
                    file_tree=file_tree, readme=readme,
                    language_name=get_language_name(request.language),
                    structure_format=structure_format,
                    page_count=effective_page_count,
                    wiki_type=wiki_type_label,
                )

            from api.wiki_guidance import append_guidance
            from api.wiki_storage import get_storage_dir

            composed_prompt = append_guidance(structure_prompt, job.guidance)
            # Extra-strong reminder appended on retry — claude-code-subscription
            # occasionally thinks it's "continuing" a prior response and skips
            # the opening <wiki_structure> tag entirely. (The XML parser has
            # recovery logic for that case but the retry is cheaper when we
            # spot the symptom up front.)
            retry_reminder = (
                "\n\n---\n\n"
                "IMPORTANT: This is a fresh, standalone response. There is no "
                "prior truncated output to continue. Your response MUST begin "
                "with the literal characters `<wiki_structure>` on the first "
                "line (optionally preceded only by a ```xml fence). Do NOT "
                "start with commentary, narration, or phrases like "
                "'Continuing from...' or 'Here is the XML'. Output ONLY the "
                "XML."
            )

            MAX_ATTEMPTS = 3
            wiki_structure = None
            last_error: Optional[Exception] = None
            for attempt in range(1, MAX_ATTEMPTS + 1):
                prompt_this_try = composed_prompt + (retry_reminder if attempt > 1 else "")
                # effort=max gives the CLI a larger per-message output budget
                # (structure XML for 30+ pages can exceed the default cap).
                xml_response = await call_llm(
                    request.provider, request.model, prompt_this_try,
                    effort="max",
                )
                logger.info(
                    f"[{job_id}] Structure LLM response (attempt {attempt}/{MAX_ATTEMPTS}): "
                    f"{len(xml_response)} chars"
                )

                # Save raw response for debug — overwritten each attempt.
                try:
                    debug_dir = os.path.join(
                        get_storage_dir(job.owner, job.repo, job.repo_type, job.language,
                                        getattr(job, "branch", None),
                                        getattr(job, "subfolder", "")), "debug"
                    )
                    os.makedirs(debug_dir, exist_ok=True)
                    with open(os.path.join(debug_dir, "structure_response.xml"), "w", encoding="utf-8") as _f:
                        _f.write(xml_response)
                except Exception as _e:
                    logger.debug(f"[{job_id}] Failed to save structure response: {_e}")

                # Reject head-truncated responses — the parser's
                # "recovery" path would silently produce a partial wiki
                # (lost title, sections, first N pages). A degraded
                # wiki masquerading as complete is worse UX than a
                # clean retry. We RETRY until we get a complete
                # response, and only fail the job if MAX_ATTEMPTS
                # exhaust. The recovery path in parse_wiki_structure_xml
                # remains as defense-in-depth for the all-other-
                # attempts-truncated case, but we prefer not to fall
                # back to it.
                stripped = xml_response.strip()
                if stripped.startswith("```"):
                    stripped = re.sub(r'^```\w*\n?', '', stripped)
                # Head-truncation guard: reject only if the OPENING tag is
                # absent entirely. A leading preamble before <wiki_structure>
                # is fine — parse_wiki_structure_xml extracts the tag block from
                # anywhere — so we must not require it at the very start (the LLM
                # commonly prepends a sentence, esp. on small repos, which caused
                # spurious 3-attempt failures).
                has_open_tag = "<wiki_structure>" in stripped
                if not has_open_tag:
                    logger.warning(
                        f"[{job_id}] Attempt {attempt}: response missing opening "
                        f"<wiki_structure> tag (head={stripped[:120]!r}). Retrying."
                    )
                    last_error = ValueError("missing <wiki_structure> opening tag")
                    continue

                try:
                    # Only the large tier produces <section> tags (via
                    # structure_format_comprehensive.md). Small/medium use
                    # the concise format with pages only.
                    wiki_structure = parse_wiki_structure_xml(xml_response, expect_sections=(request.tier == "large"))
                    break  # success
                except Exception as e:
                    last_error = e
                    head = xml_response[:500].replace("\n", " ")
                    tail = xml_response[-500:].replace("\n", " ")
                    logger.error(f"[{job_id}] Attempt {attempt} parse failed: {e}")
                    logger.error(f"[{job_id}]   head: {head}")
                    logger.error(f"[{job_id}]   tail: {tail}")

            if wiki_structure is None:
                raise RuntimeError(
                    f"Structure LLM call failed after {MAX_ATTEMPTS} attempts: {last_error}"
                )
            job.wiki_structure = wiki_structure
            job.pages_total = len(wiki_structure["pages"])

            for page in wiki_structure["pages"]:
                job.pages[page["id"]] = PageStatus(
                    page_id=page["id"], title=page["title"], status="pending",
                )

            job.progress_pct = 0.4
            _save_manifest(job, request)
            logger.info(f"[{job_id}] Wiki structure determined: {job.pages_total} pages")

        if job.status == JobStatus.CANCELLED:
            return

        # ---- Phase 4: Generate pages ----
        job.status = JobStatus.GENERATING_PAGES
        job.updated_at = time.time()

        concurrency = 1 if request.provider == "claude-code-subscription" else MAX_CONCURRENT_PAGES
        semaphore = asyncio.Semaphore(concurrency)
        # Large tier uses the saved Phase 1 snapshot for Grep/Read tool access
        # during page generation (stable path). Small/medium skip Phase 1 so
        # use repo_path directly.
        effective_repo_path = save_repo_dir if request.tier == "large" else repo_path
        wiki_structure = job.wiki_structure

        if request.tier == "large":
            # Build page catalog: maps package name → (page_id, page_title) for cross-linking
            page_catalog = {}
            for p in wiki_structure["pages"]:
                for pkg in p.get("packages", []):
                    page_catalog[pkg] = (p["id"], p["title"])

            logger.info(f"[{job_id}] Deep mode: generating {job.pages_total} pages (callgraph: {len(callgraph)} pkgs, catalog: {len(page_catalog)} entries)")
            tasks = [
                deep_generate_page(job_id, job, p, effective_repo_path,
                                   packages_data, request, semaphore,
                                   callgraph=callgraph, page_catalog=page_catalog)
                for p in wiki_structure["pages"]
            ]
            await _gather_pages(tasks)

            # Phase 5: Cross-reference pages
            if job.status != JobStatus.CANCELLED:
                job.current_step = "Generating cross-reference pages"
                await generate_cross_references(
                    job_id, job, analysis_report, request,
                    callgraph=callgraph, page_catalog=page_catalog,
                    repo_path=effective_repo_path,
                )
        else:
            # Standard mode: single-round page generation
            async def generate_one_page(page_info: dict):
                page_id = page_info["id"]
                async with semaphore:
                    if job.status == JobStatus.CANCELLED:
                        return
                    if job.pages.get(page_id) and job.pages[page_id].status == "completed" and job.pages[page_id].content:
                        return
                    job.pages[page_id].status = "generating"
                    job.current_step = f"Generating: {page_info['title']}"
                    job.updated_at = time.time()
                    logger.info(f"[{job_id}] Generating page: {page_info['title']}")

                    try:
                        file_paths = page_info.get("filePaths", [])
                        file_paths_formatted = '\n'.join(f"- {p}" for p in file_paths)

                        page_template = wiki_prompts.load("page_standard")
                        page_prompt = page_template.format(
                            page_title=page_info["title"],
                            file_paths_formatted=file_paths_formatted,
                            language_name=get_language_name(request.language),
                        )

                        from api.wiki_guidance import append_guidance
                        content = await call_llm(
                            request.provider, request.model,
                            append_guidance(page_prompt, job.guidance),
                            cwd=effective_repo_path,
                        )
                        job.pages[page_id].status = "completed"
                        job.pages[page_id].content = content

                        for p in job.wiki_structure["pages"]:
                            if p["id"] == page_id:
                                p["content"] = content
                                break

                        job.pages_completed += 1
                        job.progress_pct = 0.4 + 0.6 * (job.pages_completed / job.pages_total)
                        job.updated_at = time.time()
                        _save_page_md(job, page_id, content)
                        _save_manifest(job, request)
                        logger.info(f"[{job_id}] Page completed: {page_info['title']} ({job.pages_completed}/{job.pages_total})")

                    except (RateLimitError, RetryableError):
                        # Job pause, never a page failure — mirror the deep
                        # tier: reset for resume, raise to the executor.
                        job.pages[page_id].status = "pending"
                        job.pages[page_id].error = None
                        raise
                    except Exception as e:
                        logger.error(f"[{job_id}] Page generation failed for {page_id}: {e}")
                        job.pages[page_id].status = "failed"
                        job.pages[page_id].error = str(e)

            tasks = [generate_one_page(p) for p in wiki_structure["pages"]]
            await _gather_pages(tasks)

        # ---- Done ----
        job.status = JobStatus.COMPLETED
        job.progress_pct = 1.0
        job.current_step = "Completed"
        job.updated_at = time.time()
        _save_manifest(job, request)
        logger.info(f"[{job_id}] Wiki generation completed")

    except asyncio.CancelledError:
        job.status = JobStatus.CANCELLED
        job.current_step = "Cancelled"
        job.updated_at = time.time()
        logger.info(f"[{job_id}] Job cancelled")
    except (RateLimitError, RetryableError):
        # Propagate recoverable errors UP so the multi-module orchestrator
        # / outer handler / executor can transition the parent PreludeJob
        # to RATE_LIMITED (with retry_at) — engaging auto-resume instead
        # of silently swallowing the error as a per-module failure.
        # Without this, the generic `except Exception` below would
        # capture RateLimitError, set job.status=FAILED with the error
        # string, and _generate_single_repo would re-raise as
        # RuntimeError — losing the "this is a quota wall, not a bug"
        # signal. (User-reported, 2026-04-30: monthly limit re-hit
        # mid-run at page 28, orchestrator swallowed RateLimitError
        # at this layer despite earlier orchestrator-level fix.)
        raise
    except Exception as e:
        job.status = JobStatus.FAILED
        job.error = str(e)
        job.current_step = f"Failed: {str(e)[:100]}"
        job.updated_at = time.time()
        logger.error(f"[{job_id}] Wiki generation failed: {e}", exc_info=True)


# ---------------------------------------------------------------------------
# Public API functions (called from api.py endpoints)
# ---------------------------------------------------------------------------

async def start_generation(request: WikiGenerateRequest) -> str:
    """Start a wiki generation job. Returns the job_id."""
    job_id = str(uuid.uuid4())
    job = WikiJob(
        job_id=job_id,
        owner=request.owner,
        repo=request.repo,
        repo_type=request.repo_type,
        repo_url=request.repo_url,
        local_path=request.local_path,
        provider=request.provider,
        model=request.model,
        language=request.language,
        branch=request.branch,  # Phase 3: branch is part of wiki identity
        subfolder=request.subfolder,  # subfolder scope (part of identity)
        tier=request.tier,
        created_at=time.time(),
        updated_at=time.time(),
    )
    async with _lock:
        _jobs[job_id] = job
        task = asyncio.create_task(run_wiki_generation(job_id, request))
        _job_tasks[job_id] = task
    logger.info(f"Started wiki generation job: {job_id}")
    return job_id


def get_job_status(job_id: str) -> Optional[WikiJob]:
    """Get the current status of a job."""
    return _jobs.get(job_id)


async def cancel_job(job_id: str) -> bool:
    """Cancel a running job."""
    async with _lock:
        job = _jobs.get(job_id)
        if not job:
            return False
        job.status = JobStatus.CANCELLED
        task = _job_tasks.get(job_id)
        if task and not task.done():
            task.cancel()
    return True

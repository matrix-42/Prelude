import io
import os
import logging
import re
import zipfile
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from typing import List, Optional, Dict, Any, Literal
import json
from datetime import datetime, timezone
from pydantic import BaseModel, Field
import asyncio

# Configure logging
from api.logging_config import setup_logging

setup_logging()
logger = logging.getLogger(__name__)

from api import audit  # audit-log emit helper (never raises into callers)


# Initialize FastAPI app
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app: "FastAPI"):
    """Startup / shutdown wiring for the durable job system.

    Sequence:
      1. Construct JobStore.
      2. reconcile_on_startup — graceful → PENDING(URGENT); crash → FAILED.
      3. Side-effect-import api.jobs.generate_wiki to register handlers.
      4. Start JobExecutor.run() and JobScheduler.run() as asyncio tasks.
    Shutdown:
      1. executor.shutdown(grace) — two-phase drain. Returns True only if
         every in-flight task drained, in which case shutdown_clean=true
         is set in the DB.
      2. scheduler.stop() and cancel its task.
    """
    import asyncio
    from api.job_store import JobStore
    from api.job_executor import JobExecutor
    from api.job_scheduler import JobScheduler
    import api.jobs.generate_wiki  # noqa: F401  side-effect: register handler
    import api.jobs.stale_update    # noqa: F401  side-effect: register handler
    import api.jobs.conflict_reconcile  # noqa: F401  side-effect: register handler
    import api.jobs.faq_maintenance  # noqa: F401  side-effect: register handler

    # Test-only stub override. Loaded ONLY when PRELUDE_TEST_HANDLER is
    # non-empty. Replaces the GENERATE_WIKI handler with a canned stub
    # so Playwright tests can drive the full executor + store + scheduler
    # stack without hitting the real `claude` binary.
    if (os.environ.get("PRELUDE_TEST_HANDLER") or "").strip():
        from api.jobs import _test_stubs
        _test_stubs.install_from_env()

    # Default 15s — NOT a "wait for the job to finish" budget. executor.shutdown()
    # waits on the whole job task (a wiki job is hours: many modules × pages ×
    # LLM rounds), so it can never drain inside any restart window. Resume is
    # safe unconditionally via the rescue path (job_executor.py: cancel →
    # PENDING(URGENT) + reconcile_on_startup always-rescue). 15s only needs to
    # cover clean task unwind so the in-flight round-cache file closes properly.
    # The env override exists for tests (which may want 0 or a large value).
    grace = int(os.environ.get("PRELUDE_SHUTDOWN_GRACE_SECONDS", "15"))

    # Dev convenience: auto-generate a Fernet key at ~/.prelude/secret.key
    # if no PRELUDE_SECRET_KEY env / file is configured. Without this,
    # any token submission returns 503 from /api/wiki/generate ("token
    # storage disabled"). Production deployments pre-provision the key
    # via env or a mounted file — those paths short-circuit before the
    # auto-gen runs. Unit tests bypass this by NOT entering the lifespan.
    try:
        from api import secret_store as _ss
        _ss.ensure_dev_key_persisted()
    except Exception as e:
        logger.warning(f"secret_store: dev key auto-gen failed: {e}")

    # Single-instance guard: refuse to start a second instance against the same
    # data volume — it would corrupt jobs.db and double-run the scheduler. Taken
    # BEFORE we open the store. The lock lives next to jobs.db (PRELUDE_DB_PATH
    # dir, or ~/.prelude), so it's naturally isolated in tests/e2e. Tolerates a
    # draining predecessor during a rolling redeploy (waits, then takes over).
    try:
        from api import single_instance
        _db_path = os.environ.get(
            "PRELUDE_DB_PATH",
            os.path.expanduser(os.path.join("~", ".prelude", "jobs.db")),
        )
        single_instance.acquire_single_instance_lock(
            os.path.dirname(os.path.abspath(_db_path)) or "."
        )
    except Exception:
        logger.error(
            "single-instance lock not acquired; refusing to start", exc_info=True
        )
        raise

    store = JobStore()
    await store.reconcile_on_startup()
    # Phase 2 / T1: one-shot scrub of any pre-existing plaintext tokens in
    # legacy jobs/schedules rows. Idempotent — runs every startup.
    _scrubbed = await store.scrub_legacy_tokens()
    if _scrubbed["jobs_scrubbed"] or _scrubbed["schedules_scrubbed"]:
        logger.info(f"scrubbed legacy plaintext tokens: {_scrubbed}")

    # Branch-as-identity: there is NO legacy migration. Both the 4-part
    # wikicache-DIR migration and the repo-KEY migration were removed once
    # legacy 4-part data was purged — all keys are constructed 5-part and
    # `make_repo_key` raises on a branchless key. The scheduler's fire-time
    # guard (job_scheduler `_fire_cron_schedules` →
    # "schedule_refused_branchless") remains the safety net: it refuses to
    # fire any non-5-part STALE_UPDATE schedule, so a stray legacy row still
    # cannot bypass the branch drift invariant.

    # Seed the global Auto Correction schedule (default ON; INSERT OR IGNORE so
    # an operator's toggle survives restarts). Runs before the scheduler task
    # spawns. See docs/CONFLICT_FEEDBACK_DESIGN.md.
    try:
        from api.job_model import JobType as _JT
        from api.job_store import (
            SENTINEL_CONFLICT_REPO_KEY as _AC_KEY,
            DEFAULT_CONFLICT_CRON as _AC_CRON_SEED,
        )
        await store.ensure_schedule_exists(
            job_type=_JT.CONFLICT_RECONCILE, repo_key=_AC_KEY,
            cron=_AC_CRON_SEED, enabled=True,
        )
    except Exception as e:
        logger.error(f"conflict schedule seed failed: {e}", exc_info=True)

    # Seed the global FAQ maintenance schedule (same sentinel pattern; default
    # ON; INSERT OR IGNORE so an operator's toggle survives restarts).
    try:
        from api.job_model import JobType as _JT2
        from api.job_store import (
            SENTINEL_CONFLICT_REPO_KEY as _FAQ_KEY,
            DEFAULT_FAQ_CRON as _FAQ_CRON_SEED,
        )
        await store.ensure_schedule_exists(
            job_type=_JT2.FAQ_MAINTENANCE, repo_key=_FAQ_KEY,
            cron=_FAQ_CRON_SEED, enabled=True,
        )
    except Exception as e:
        logger.error(f"faq schedule seed failed: {e}", exc_info=True)

    executor = JobExecutor(store)
    scheduler = JobScheduler(store)

    exec_task = asyncio.create_task(executor.run(), name="job-executor")
    sched_task = asyncio.create_task(scheduler.run(), name="job-scheduler")

    # Startup audit sweep (no-lost-pages): re-run the completion audit for
    # the latest COMPLETED generate job of every wiki and enqueue missing
    # backfills — covers a crash landing between a parent's COMPLETED
    # transition and its successor enqueue (audit otherwise runs only at
    # job completion, so that hole would never be retried). Best-effort.
    try:
        from api.jobs.generate_wiki import audit_backfill_sweep
        _swept = await audit_backfill_sweep(store)
        if _swept:
            logger.warning(f"startup audit sweep enqueued {_swept} backfill(s)")
    except Exception as e:
        logger.error(f"startup audit sweep failed: {e}", exc_info=True)

    # Analytics maintenance (docs/STATISTICS_SPEC.md §1): hourly sweep of
    # timed-out active interactions → incomplete; retention prune at startup
    # then at most once per 24h. Best-effort — a maintenance failure must
    # never affect the server.
    async def _analytics_maintenance_loop():
        from api.analytics_store import AnalyticsStore as _AS
        astore = _AS()
        hours = 24  # force a prune on the first tick (startup)
        while True:
            try:
                marked = await astore.mark_incomplete_interactions()
                if marked:
                    logger.info(f"analytics maintenance: {marked} interaction(s)"
                                " marked incomplete")
            except Exception as e:
                logger.warning(f"analytics incomplete-sweep failed: {e}")
            if hours >= 24:
                try:
                    pruned = await astore.prune_expired()
                    if pruned:
                        logger.info(f"analytics maintenance: pruned {pruned}"
                                    " expired event(s)")
                except Exception as e:
                    logger.warning(f"analytics prune failed: {e}")
                hours = 0
            await asyncio.sleep(3600)
            hours += 1

    analytics_task = asyncio.create_task(_analytics_maintenance_loop(),
                                         name="analytics-maintenance")

    _app.state.store = store
    _app.state.executor = executor
    _app.state.scheduler = scheduler

    await audit.record(store, action=audit.A.SYSTEM_STARTUP, actor_kind="system")

    try:
        yield
    finally:
        analytics_task.cancel()
        try:
            await asyncio.wait_for(analytics_task, timeout=2)
        except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
            pass
        await audit.record(store, action=audit.A.SYSTEM_SHUTDOWN,
                           actor_kind="system")
        try:
            await executor.shutdown(grace_seconds=grace)
        except Exception:
            pass
        scheduler.stop()
        sched_task.cancel()
        exec_task.cancel()
        for t in (exec_task, sched_task):
            try:
                await asyncio.wait_for(t, timeout=2)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass


app = FastAPI(
    title="Streaming API",
    description="API for streaming chat completions",
    lifespan=lifespan,
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Allows all origins
    allow_credentials=True,
    allow_methods=["*"],  # Allows all methods
    allow_headers=["*"],  # Allows all headers
)

# Compress large JSON responses (U14e, 2026-07-13): /api/wiki_cache for a
# 217-page wiki is ~9.5 MB raw and dominated the repo page's time-to-content;
# gzip cuts it ~3-4x. minimum_size keeps small responses untouched.
from fastapi.middleware.gzip import GZipMiddleware
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Helper function to get the prelude cache root path
def get_prelude_default_root_path():
    import api.wiki_storage as wiki_storage

    return wiki_storage.get_prelude_root()

# --- Pydantic Models ---
class WikiPage(BaseModel):
    """
    Model for a wiki page.
    """
    id: str
    title: str
    content: str
    filePaths: List[str]
    importance: str # Should ideally be Literal['high', 'medium', 'low']
    relatedPages: List[str]

class AutoUpdateStatus(BaseModel):
    enabled: bool
    cron: Optional[str] = None
    next_run_at: Optional[str] = None   # ISO timestamp
    last_run_at: Optional[str] = None   # ISO timestamp
    last_run_status: Optional[str] = None  # "completed" | "failed" | "running" | ...


class ProcessedProjectEntry(BaseModel):
    id: str  # Filename
    owner: str
    repo: str
    name: str  # owner/repo
    repo_type: str # Renamed from type to repo_type for clarity with existing models
    submittedAt: int # Timestamp
    language: str # Extracted from filename
    # Phase 4 E: branch identity is part of every wiki. Branch-aware
    # storage dirs surface the human-readable branch from
    # `generation.yaml`; pre-multi-module legacy dirs (post-migration:
    # none on supported deployments) carry `null`.
    branch: Optional[str] = None
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). "" / None ⇒ whole-repo
    # wiki; a non-empty value is the subfolder this wiki is rooted at, so the
    # FE can render scoped wikis distinctly and build `?subfolder=` URLs.
    subfolder: Optional[str] = None
    title: Optional[str] = None  # wiki_structure.title from manifest
    description: Optional[str] = None  # wiki_structure.description
    git: Optional[Dict[str, Any]] = None  # Git metadata captured at generation time
    repo_url: Optional[str] = None   # remote URL for github/gitlab/bitbucket repos
    # Token-expiry design (danger zone D9): additive, Optional — cards
    # without a stored token carry None and render exactly as before.
    # `token_state` mirrors _token_state(): ok|expiring|expired|unknown.
    token_state: Optional[str] = None
    token_days_left: Optional[int] = None
    local_path: Optional[str] = None  # absolute path for local repos
    auto_update: Optional[AutoUpdateStatus] = None
    # Card stat chips (2026-07-10): additive, Optional — a count that can't
    # be computed (fs hiccup, FAQ store absent) stays None and the card
    # simply omits that chip. `module_count` is None for a single-module /
    # whole-repo wiki; the FE shows it only when > 1.
    page_count: Optional[int] = None
    module_count: Optional[int] = None
    faq_count: Optional[int] = None
    # Live-generation badge (2026-07-18): an active GENERATE_WIKI job exists
    # for this wiki. Additive/Optional — absent renders exactly as before.
    generating: Optional[bool] = None
    generating_pages: Optional[int] = None   # live pages_completed
    generating_paused: Optional[bool] = None  # job is RATE_LIMITED (auto-resumes)

class RepoInfo(BaseModel):
    owner: str
    repo: str
    type: str
    token: Optional[str] = None
    localPath: Optional[str] = None
    repoUrl: Optional[str] = None


class WikiSection(BaseModel):
    """
    Model for the wiki sections.
    """
    id: str
    title: str
    pages: List[str]
    subsections: Optional[List[str]] = None


class WikiStructureModel(BaseModel):
    """
    Model for the overall wiki structure.
    """
    id: str
    title: str
    description: str
    pages: List[WikiPage]
    sections: Optional[List[WikiSection]] = None
    rootSections: Optional[List[str]] = None

class WikiCacheData(BaseModel):
    """
    Model for the data to be stored in the wiki cache.
    """
    wiki_structure: WikiStructureModel
    generated_pages: Dict[str, WikiPage]
    repo_url: Optional[str] = None  #compatible for old cache
    repo: Optional[RepoInfo] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    git: Optional[Dict[str, Any]] = None  # Git metadata captured at generation time
    guidance_used: Optional[str] = None  # Frozen snapshot of guidance used at generation
    multi_module: Optional[bool] = False
    file_filters: Optional[Dict[str, Optional[str]]] = None  # excluded/included dirs/files from last generation

class WikiCacheRequest(BaseModel):
    """
    Model for the request body when saving wiki cache.

    Phase 3/4: `branch` is branch-as-identity — when set, the cache write
    lands in the 5-part `{type}__{owner}__{repo}__b-<hex>__{lang}` storage
    dir so wikis on different branches coexist as DISTINCT entries.
    """
    repo: RepoInfo
    language: str
    wiki_structure: WikiStructureModel
    generated_pages: Dict[str, WikiPage]
    provider: str
    model: str
    branch: Optional[str] = None
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). Empty/None ⇒ whole-repo
    # (byte-identical to today); a non-empty value writes to the scoped dir.
    subfolder: Optional[str] = None

class WikiExportRequest(BaseModel):
    """
    Model for requesting a wiki export.
    """
    repo_url: str = Field(..., description="URL of the repository")
    pages: List[WikiPage] = Field(..., description="List of wiki pages to export")
    format: Literal["markdown", "json"] = Field(..., description="Export format (markdown or json)")

class AuthorizationConfig(BaseModel):
    code: str = Field(..., description="Authorization code")

from api.config import configs, WIKI_AUTH_MODE, WIKI_AUTH_CODE

@app.get("/lang/config")
async def get_lang_config():
    return configs["lang_config"]

@app.get("/auth/status")
async def get_auth_status():
    """
    Check if authentication is required for the wiki.
    """
    return {"auth_required": WIKI_AUTH_MODE}

@app.post("/auth/validate")
async def validate_auth_code(request: AuthorizationConfig):
    """
    Check authorization code.
    """
    return {"success": WIKI_AUTH_CODE == request.code}


@app.post("/export/wiki")
async def export_wiki(request: WikiExportRequest):
    """
    Export wiki content as Markdown or JSON.

    Args:
        request: The export request containing wiki pages and format

    Returns:
        A downloadable file in the requested format
    """
    try:
        logger.info(f"Exporting wiki for {request.repo_url} in {request.format} format")

        # Extract repository name from URL for the filename
        repo_parts = request.repo_url.rstrip('/').split('/')
        repo_name = repo_parts[-1] if len(repo_parts) > 0 else "wiki"

        # Get current timestamp for the filename
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        if request.format == "markdown":
            # Generate Markdown content
            content = generate_markdown_export(request.repo_url, request.pages)
            filename = f"{repo_name}_wiki_{timestamp}.md"
            media_type = "text/markdown"
        else:  # JSON format
            # Generate JSON content
            content = generate_json_export(request.repo_url, request.pages)
            filename = f"{repo_name}_wiki_{timestamp}.json"
            media_type = "application/json"

        # Create response with appropriate headers for file download
        response = Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": f"attachment; filename={filename}"
            }
        )

        return response

    except Exception as e:
        error_msg = f"Error exporting wiki: {str(e)}"
        logger.error(error_msg)
        raise HTTPException(status_code=500, detail=error_msg)

def _allowed_local_repo_roots() -> list[str]:
    """Realpath'd allow-list of root directories from
    `PRELUDE_LOCAL_REPO_ROOTS` (colon-separated, PATH-style).

    Returns an empty list if the env var is unset — in that case the
    caller falls back to the home-dir-minus-hidden-dirs rule. Used by
    callers that want the explicit list (e.g. for the 403 response body
    `configured_roots` field).
    """
    raw = os.environ.get("PRELUDE_LOCAL_REPO_ROOTS") or ""
    out: list[str] = []
    for c in (p for p in raw.split(":") if p):
        try:
            out.append(os.path.realpath(os.path.expanduser(c)))
        except Exception:  # malformed path; skip silently
            continue
    return out


def _is_within_allowed_local_repo_root(path: str) -> bool:
    """Decide whether `path` is reachable through `/local_repo/structure`.

    Two modes:

    1. **Explicit env list** — if `PRELUDE_LOCAL_REPO_ROOTS` is set, the
       allow-list IS that list (after `realpath` + `expanduser`). Any
       path outside is denied. Useful when the user wants to extend
       beyond home (e.g. `/Volumes/external_drive/code`) or restrict
       to a single subtree.

    2. **Default — anywhere under `$HOME` except hidden directories.**
       A path is allowed iff its `realpath` is `$HOME` or under it AND
       no path segment from `$HOME` downward starts with `.`. This
       blocks `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config`, `~/.kube`,
       `~/.docker`, etc. — where credentials live by Unix convention —
       while allowing any folder layout the user actually picks for
       their repos. Principled rule, no arbitrary dev-folder list.

    `realpath` is used everywhere so symlinks (e.g. inside `~/code/`
    pointing at `/etc`) cannot escape.
    """
    try:
        real = os.path.realpath(os.path.expanduser(path))
    except Exception:
        return False

    # Mode 1: explicit env wins.
    explicit = _allowed_local_repo_roots()
    if explicit:
        for root in explicit:
            if real == root or real.startswith(root + os.sep):
                return True
        return False

    # Mode 2: default = $HOME minus hidden subdirectories.
    try:
        home = os.path.realpath(os.path.expanduser("~"))
    except Exception:
        return False
    if not (real == home or real.startswith(home + os.sep)):
        return False
    rel = os.path.relpath(real, home)
    if rel == ".":
        return True
    return not any(part.startswith(".") for part in rel.split(os.sep))


@app.get("/local_repo/structure")
async def get_local_repo_structure(path: str = Query(None, description="Path to local repository")):
    """Return the file tree and README content for a local repository.

    Access is restricted to paths under `_allowed_local_repo_roots()`
    (configurable via `PRELUDE_LOCAL_REPO_ROOTS`). Anything outside —
    including arbitrary system paths like `/etc` — returns 403. The
    allow-list is consulted *after* the existence check so a path that
    simply doesn't exist still returns 404 (matches caller expectation
    and the spec).
    """
    if not path:
        return JSONResponse(
            status_code=400,
            content={"error": "No path provided. Please provide a 'path' query parameter."}
        )

    if not os.path.isdir(path):
        return JSONResponse(
            status_code=404,
            content={"error": f"Directory not found: {path}"}
        )

    if not _is_within_allowed_local_repo_root(path):
        explicit = _allowed_local_repo_roots()
        if explicit:
            detail = {
                "error": "Path is outside the configured local-repo allow-list.",
                "configured_roots": explicit,
                "hint": "PRELUDE_LOCAL_REPO_ROOTS is set; this path is not under any of those roots.",
            }
        else:
            detail = {
                "error": "Path is not under your home directory or is under a hidden directory (e.g. ~/.ssh, ~/.aws).",
                "hint": "By default only paths under $HOME excluding hidden subdirs are allowed. Set PRELUDE_LOCAL_REPO_ROOTS=<colon-separated paths> to override.",
            }
        return JSONResponse(status_code=403, content=detail)

    try:
        logger.info(f"Processing local repository at: {path}")
        file_tree_lines = []
        readme_content = ""

        for root, dirs, files in os.walk(path):
            # Exclude hidden dirs/files and virtual envs
            dirs[:] = [d for d in dirs if not d.startswith('.') and d != '__pycache__' and d != 'node_modules' and d != '.venv']
            for file in files:
                if file.startswith('.') or file == '__init__.py' or file == '.DS_Store':
                    continue
                rel_dir = os.path.relpath(root, path)
                rel_file = os.path.join(rel_dir, file) if rel_dir != '.' else file
                file_tree_lines.append(rel_file)
                # Find README.md (case-insensitive)
                if file.lower() == 'readme.md' and not readme_content:
                    try:
                        with open(os.path.join(root, file), 'r', encoding='utf-8') as f:
                            readme_content = f.read()
                    except Exception as e:
                        logger.warning(f"Could not read README.md: {str(e)}")
                        readme_content = ""

        file_tree_str = '\n'.join(sorted(file_tree_lines))
        return {"file_tree": file_tree_str, "readme": readme_content}
    except Exception as e:
        logger.error(f"Error processing local repository: {str(e)}")
        return JSONResponse(
            status_code=500,
            content={"error": f"Error processing local repository: {str(e)}"}
        )

def generate_markdown_export(repo_url: str, pages: List[WikiPage]) -> str:
    """
    Generate Markdown export of wiki pages.

    Args:
        repo_url: The repository URL
        pages: List of wiki pages

    Returns:
        Markdown content as string
    """
    # Start with metadata
    markdown = f"# Wiki Documentation for {repo_url}\n\n"
    markdown += f"Generated on: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"

    # Add table of contents
    markdown += "## Table of Contents\n\n"
    for page in pages:
        markdown += f"- [{page.title}](#{page.id})\n"
    markdown += "\n"

    # Add each page
    for page in pages:
        markdown += f"<a id='{page.id}'></a>\n\n"
        markdown += f"## {page.title}\n\n"



        # Add related pages
        if page.relatedPages and len(page.relatedPages) > 0:
            markdown += "### Related Pages\n\n"
            related_titles = []
            for related_id in page.relatedPages:
                # Find the title of the related page
                related_page = next((p for p in pages if p.id == related_id), None)
                if related_page:
                    related_titles.append(f"[{related_page.title}](#{related_id})")

            if related_titles:
                markdown += "Related topics: " + ", ".join(related_titles) + "\n\n"

        # Add page content
        markdown += f"{page.content}\n\n"
        markdown += "---\n\n"

    return markdown

def generate_json_export(repo_url: str, pages: List[WikiPage]) -> str:
    """
    Generate JSON export of wiki pages.

    Args:
        repo_url: The repository URL
        pages: List of wiki pages

    Returns:
        JSON content as string
    """
    # Create a dictionary with metadata and pages
    export_data = {
        "metadata": {
            "repository": repo_url,
            "generated_at": datetime.now().isoformat(),
            "page_count": len(pages)
        },
        "pages": [page.model_dump() for page in pages]
    }

    # Convert to JSON string with pretty formatting
    return json.dumps(export_data, indent=2)

# --- Backend-driven wiki generation endpoints ---
# Routed through the new control plane (JobStore + JobExecutor). The legacy
# in-memory _jobs dict is still used internally as the live progress store
# while a job is running (the bridge in api/jobs/generate_wiki.py mirrors it
# into the JobStore at 1s cadence). Frontend response shape is unchanged.
from api.wiki_generator import WikiGenerateRequest
from api.job_model import (
    IdempotencyConflict, JobProgress, JobStatus, JobType, Priority,
    TriggerType, make_repo_key, parse_repo_key,
)


def _get_store():
    """Resolve the request-scoped JobStore from app.state (wired in main.py)
    or fall back to a singleton on first use (so tests that don't go through
    lifespan still work)."""
    store = getattr(app.state, "store", None)
    if store is None:
        from api.job_store import JobStore
        store = JobStore()
        app.state.store = store
    return store


def _get_executor():
    return getattr(app.state, "executor", None)


@app.post("/api/wiki/generate")
async def wiki_generate(request: WikiGenerateRequest, http_request: Request):
    """Create a GENERATE_WIKI job. Idempotent on (repo, params_hash).

    Returns 200 with the existing job_id if a same-params active job
    exists. Returns 409 with the existing job's id+params if a
    different-params active job exists for the same repo. Otherwise
    creates a new job.

    Also persists file_filters to generation.yaml atomically before the job
    starts, so the values are durable even if the job fails mid-run.
    """
    # Ensure the handler is registered (side-effect import).
    import api.jobs.generate_wiki  # noqa: F401

    store = _get_store()
    params = request.model_dump(exclude_none=False)

    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). Validate FIRST → 400 on an
    # unsafe value. "" = whole repo: pop it from params so the persisted job is
    # BYTE-IDENTICAL to pre-feature jobs (subfolder is also excluded from
    # params_hash; the repo_key carries the identity). Non-empty: persist the
    # normalized value so the handler roots generation there.
    from api.job_model import normalize_subfolder
    try:
        _sub = normalize_subfolder(request.subfolder)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if _sub:
        params["subfolder"] = _sub
    else:
        params.pop("subfolder", None)

    # Phase 3: resolve the CANONICAL branch (D3 — repo's real default,
    # never assume 'main'). Persist into params.branch and into the
    # repo_key so two branches of the same repo coexist as DISTINCT
    # wikis. Fail-closed if unresolvable.
    from api.branch_resolve import resolve_canonical_branch, BranchResolutionError
    try:
        canonical_branch = resolve_canonical_branch(
            requested_branch=request.branch,
            repo_type=request.repo_type,
            repo_url=request.repo_url,
            local_path=request.local_path,
            token=request.token,
        )
    except BranchResolutionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    params["branch"] = canonical_branch
    # repo_key folds (branch, subfolder) into the identity segment so the
    # whole-repo wiki and a subfolder wiki of the same repo+branch are DISTINCT
    # jobs/cache/secret scopes (no idempotency collision between them).
    repo_key = make_repo_key(
        request.repo_type, request.owner, request.repo, request.language,
        canonical_branch, _sub,
    )

    # force_rebuild is a one-shot pre-job operation: purge artifacts now,
    # then drop the flag before storing params so resume/retry never re-purges.
    #
    # GUARD (codex-reviewed): never purge while an active job owns this scope.
    # The purge is an rmtree of the wiki dir; if a GENERATE_WIKI/STALE_UPDATE job
    # is mid-run on this exact repo_key, the rmtree destroys its in-flight output
    # (generation.yaml, completed pages) and the request is then idempotency-
    # collapsed onto that very job (200, no new job) — silently corrupting it.
    # Reject with 409 scope_busy instead so the caller cancels the run first.
    if params.get("force_rebuild", False):
        busy = (await store.get_active_jobs(JobType.GENERATE_WIKI, repo_key)
                or await store.get_active_jobs(JobType.STALE_UPDATE, repo_key))
        if busy:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "scope_busy",
                    "existing_job_id": busy[0].job_id,
                    "message": (
                        "A generation or update job is already running for this "
                        "wiki. Cancel it before requesting a force rebuild."
                    ),
                },
            )
    if params.pop("force_rebuild", False):
        from api.jobs.generate_wiki import _purge_repo_artifacts_by_key
        # Purge the dir resolved straight from repo_key (already folds in branch
        # + subfolder) — scoped wikis purge their own dir, never a sibling's.
        # OFF the event loop (S5R #2): the purge takes the per-wiki flock,
        # which an in-flight FAQ publication may hold across awaits — blocking
        # here would deadlock the loop that must run to release it.
        await asyncio.to_thread(_purge_repo_artifacts_by_key, repo_key)

    # T1: never persist the raw token in jobs.db params. If a token was
    # supplied, encrypt it via the secret store and save under repo_key;
    # the handler reads it back at clone time. Fail-closed: if no
    # encryption key is configured the request is rejected (we will NOT
    # silently plaintext-persist).
    raw_token = params.pop("token", None)
    if raw_token:
        from api import secret_store
        if not secret_store.is_enabled():
            raise HTTPException(
                status_code=503,
                detail=(
                    "Token storage is disabled: server has no PRELUDE_SECRET_KEY "
                    "configured. Set one at deploy time to enable encrypted "
                    "token storage. (Tokens are never stored in plaintext.)"
                ),
            )
        ct = secret_store.encrypt(raw_token)
        await store.put_secret_ct(repo_key, "token", ct)

    try:
        job = await store.create_job(
            job_type=JobType.GENERATE_WIKI,
            repo_key=repo_key,
            trigger=TriggerType.MANUAL,
            priority=Priority.HIGH,
            provider=request.provider,
            params=params,
        )
    except IdempotencyConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "idempotency_conflict",
                "existing_job_id": exc.existing_job_id,
                "existing_params": _scrub_params_for_response(exc.existing_params or {}),
            },
        )

    # Persist filters only after the job is accepted, so stored filters always
    # match the job that actually owns this run (not a 409-rejected request).
    # Phase 3: branch-aware path so two branches of the same repo don't share.
    await asyncio.to_thread(
        wiki_storage.save_file_filters,
        request.owner, request.repo, request.repo_type, request.language,
        {
            "excluded_dirs": request.excluded_dirs or "",
            "excluded_files": request.excluded_files or "",
            "included_dirs": request.included_dirs or "",
            "included_files": request.included_files or "",
        },
        canonical_branch,  # Phase 3: branch-aware filter dir
        _sub,              # scoped: filters land in this identity's dir
    )

    await audit.record(store, action=audit.A.WIKI_GENERATE, request=http_request,
                       repo_key=repo_key, target=job.job_id,
                       detail={"tier": params.get("tier"),
                               "branch": canonical_branch,
                               "provider": request.provider},
                       job_id=job.job_id)
    return {"job_id": job.job_id, "status": job.status.value.lower()}


@app.get("/api/wiki/status/{job_id}")
async def wiki_status(job_id: str):
    """Status of a wiki generation job.

    Authority follows the SCHEDULER.md "Authority" boundary contract:
    completion is derived from disk artifacts (manifest + page files),
    not from progress.pages_done. progress is used for current_step
    and the progress bar.

    Migration-only project: there is no legacy in-memory WikiJob
    fallback — every job lives in JobStore. A missing row is 404.
    """
    store = _get_store()
    job = await store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    progress = JobProgress.from_json(job.progress)
    repo_type, owner, repo, language = parse_repo_key(job.repo_key)
    # Phase 4: read the branch the job was created with, so disk reads
    # land in the correct branch-aware storage dir (no silent 4-part
    # aliasing when job.repo_key is the 5-part form).
    job_params: dict = {}
    try:
        job_params = json.loads(job.params or "{}")
    except Exception:
        job_params = {}
    job_branch = (job_params.get("branch") or "").strip() or None
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md): an omitted/empty
    # subfolder is byte-identical to today (resolves the plain branch dir).
    # Use the params value VERBATIM — P3 persists the already-normalized
    # subfolder, so re-stripping could corrupt a scope with legitimate
    # leading/trailing characters.
    job_subfolder = job_params.get("subfolder") or ""

    # Read manifest from disk — wiki_structure is not on PreludeJob.
    from api import wiki_storage
    from api.job_model import _try_split_5part as _ts5
    # Defense-in-depth: if job.repo_key is the 5-part form but
    # params.branch is missing (legacy terminal row, or a bug), recover
    # the human-readable branch from generation.yaml so we never
    # silently fall back to the 4-part path.
    if job_branch is None and _ts5(job.repo_key) is not None:
        try:
            job_branch = wiki_storage.branch_for_key(job.repo_key)
        except Exception:
            job_branch = None
        if not job_branch:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"job {job_id} carries 5-part repo_key {job.repo_key!r} "
                    "but no readable branch — wiki disk reads would alias to "
                    "the legacy 4-part path. Re-onboard the repo."
                ),
            )
    # Defense-in-depth (subfolder): when params didn't carry the subfolder but
    # the key's scope segment is NOT a bare branch_id, the subfolder is hashed
    # into the key — recover it from generation.yaml so a scoped job's status
    # reads its OWN dir. This runs regardless of whether the branch was
    # recovered above. Whole-repo keys (segment == branch_id) are detected
    # WITHOUT a disk read, so the hot status-poll path stays cheap.
    #
    # CRITICAL: the recovered value is UNVALIDATED metadata, so it is TRUSTED
    # only when `scope_id(branch, recovered) == key segment` — i.e. it actually
    # reconstructs THIS key. That guard rejects corrupt/mismatched init.subfolder
    # (which would otherwise read a sibling or whole-repo dir) and unsafe values
    # (scope_id raises on `..`/abs → caught → never a 500). On any doubt we
    # 503 (below) rather than read a wrong scope — never silently fall back to "".
    if not job_subfolder and job_branch:
        from api.job_model import branch_id as _bid, scope_id as _scope
        _p5 = _ts5(job.repo_key)
        if _p5 is not None and _p5[3] != _bid(job_branch):
            _rec = ""
            try:
                _cand = wiki_storage.subfolder_for_key(job.repo_key) or ""
                if _cand and _scope(job_branch, _cand) == _p5[3]:
                    _rec = _cand
            except Exception:
                _rec = ""
            if _rec:
                job_subfolder = _rec
            else:
                # The key is provably scoped but its subfolder is unrecoverable
                # from generation.yaml (missing / mismatched / unsafe metadata).
                # Refuse rather than silently read+report the WHOLE-REPO wiki's
                # pages for a scoped job (mirrors the branch-unrecoverable 503
                # above). Re-onboarding rewrites a consistent generation.yaml.
                raise HTTPException(
                    status_code=503,
                    detail=(
                        f"job {job_id} carries scoped repo_key {job.repo_key!r} "
                        "but its subfolder scope is unrecoverable from "
                        "generation.yaml — status would read the wrong scope. "
                        "Re-onboard the repo."
                    ),
                )
    manifest = (
        wiki_storage.read_manifest(
            owner, repo, repo_type, language, job_branch, job_subfolder,
        ) or {}
    )
    wiki_structure = manifest.get("wiki_structure", {})

    completed_pages: dict = {}
    for page in wiki_structure.get("pages", []):
        content = wiki_storage.read_page(
            owner, repo, repo_type, language, page["id"], job_branch, job_subfolder,
        )
        if not content:
            continue
        completed_pages[page["id"]] = {
            "id": page["id"],
            "title": page.get("title", page["id"]),
            "content": content,
            "filePaths": page.get("filePaths", []),
            "importance": page.get("importance", "medium"),
            "relatedPages": page.get("relatedPages", []),
        }

    pages_total = len(wiki_structure.get("pages", [])) or progress.pages_total
    pages_completed = len(completed_pages)

    # Map new JobStatus to the lowercase shape the frontend expects.
    status_map = {
        JobStatus.PENDING: "pending",
        JobStatus.RUNNING: "running",
        JobStatus.RATE_LIMITED: "rate_limited",
        JobStatus.COMPLETED: "completed",
        JobStatus.FAILED: "failed",
        JobStatus.CANCELLED: "cancelled",
    }

    return {
        "job_id": job.job_id,
        "status": status_map.get(job.status, job.status.value.lower()),
        "progress_pct": progress.pct,
        "pages_total": pages_total,
        "pages_completed": pages_completed,
        "current_step": progress.current_step,
        "error": job.error,
        "wiki_structure": wiki_structure,
        "completed_pages": completed_pages,
    }


# Phase 4: `_legacy_status_response` removed. Every job lives in
# JobStore; pre-cutover in-memory WikiJob rows do not exist on
# supported deployments (migration-only project).


@app.delete("/api/wiki/jobs/{job_id}")
async def wiki_cancel(job_id: str, request: Request = None):
    """Cancel a wiki generation job in any cancellable state.

    Migration-only project: there is no legacy in-memory WikiJob
    cancel path — missing row is 404. The single cancel impl: the
    `/api/jobs/{id}/cancel` endpoint delegates here, so auditing this
    one function covers both entry paths exactly once.
    """
    store = _get_store()
    executor = _get_executor()
    job = await store.get_job(job_id)

    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    if executor is not None:
        ok = await executor.cancel(job_id)
        if not ok:
            raise HTTPException(
                status_code=409,
                detail=f"Job is in non-cancellable state: {job.status.value}",
            )
        await audit.record(store, action=audit.A.JOB_CANCEL, request=request,
                           repo_key=job.repo_key, target=job_id, job_id=job_id)
        return {"status": "cancelled"}

    # No executor wired (running outside lifespan, e.g. some tests):
    # do a direct DB transition for PENDING/RATE_LIMITED.
    from api.job_model import now_aware as _now
    if job.status in (JobStatus.PENDING, JobStatus.RATE_LIMITED):
        await store.transition(job_id, JobStatus.CANCELLED, completed_at=_now())
        await audit.record(store, action=audit.A.JOB_CANCEL, request=request,
                           repo_key=job.repo_key, target=job_id, job_id=job_id)
        return {"status": "cancelled"}
    raise HTTPException(
        status_code=409,
        detail=f"Job is in non-cancellable state: {job.status.value}",
    )


# --- New job-system endpoints (control-plane visibility) ---

@app.get("/api/jobs")
async def list_jobs(
    repo_key: Optional[str] = None,
    job_type: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
):
    store = _get_store()
    jt = JobType(job_type) if job_type else None
    st = JobStatus(status) if status else None
    rows = await store.list_jobs(
        repo_key=repo_key, job_type=jt, status=st, limit=limit
    )
    return [_job_to_dict(j) for j in rows]


@app.get("/api/jobs/{job_id}")
async def get_job_detail(job_id: str):
    store = _get_store()
    job = await store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _job_to_dict(job)


@app.get("/api/jobs/{job_id}/events")
async def get_job_events(job_id: str, limit: int = 100):
    store = _get_store()
    job = await store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    events = await store.list_events(job_id, limit=limit)
    return [{"id": e.id, "ts": e.ts, "kind": e.kind,
             "payload": e.payload} for e in events]


# --- Encrypted secret store (Phase 2 / T1) ------------------------------
# The raw secret value is NEVER returned by any endpoint. GET only reports
# whether one is stored; PUT writes ciphertext via the secret store;
# DELETE removes it. If no encryption key is configured, writes return 503.

class _TokenPutBody(BaseModel):
    repo_key: str
    token: str
    # Same repo, other wikis (branch/subfolder scopes) holding their own copy
    # of the token get the new value too (token-expiry design, problem 3;
    # UI discloses the affected list). Only rows that ALREADY store a token
    # are updated — this can never spray a token onto unrelated wikis.
    apply_to_siblings: bool = True


def _require_5part_repo_key(repo_key: str) -> None:
    """Phase 4 E (no backward compat): every secret endpoint accepts
    ONLY the branch-aware 5-part `repo_key` shape. A 4-part key would
    silently orphan the secret slot (the actual jobs use 5-part), so
    we reject it at the perimeter with 400.
    """
    from api.job_model import _try_split_5part
    if _try_split_5part(repo_key) is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"repo_key must be the 5-part branch-aware form "
                f"`type__owner__repo__b-<hex>__lang`; got {repo_key!r}. "
                "Call /api/branch/canonical to obtain the right key."
            ),
        )


TOKEN_WARN_DAYS = int(os.environ.get("PRELUDE_TOKEN_WARN_DAYS", "14"))


def _token_state(meta: Optional[dict]) -> dict:
    """Expiry presentation state from probe metadata (danger zone D9: pure
    read-side derivation — absent metadata must degrade to 'unknown').

    States: expired > auth_failing > expiring > ok > unknown.
    `auth_failing` covers the unprobeable providers (design section 4
    ruling): expiry may be unknowable, but consecutive AUTH pull failures
    still prove the credential is dead. A probed `expired` is more
    specific, so it wins over `auth_failing`."""
    out = {"expires_at": None, "verified_at": None, "probe_error": None,
           "days_left": None, "auth_fail_count": 0, "state": "unknown"}
    if not meta:
        return out
    out["expires_at"] = meta.get("expires_at")
    out["verified_at"] = meta.get("verified_at")
    out["probe_error"] = meta.get("probe_error")
    out["auth_fail_count"] = int(meta.get("auth_fail_count") or 0)
    exp = meta.get("expires_at")
    if exp:
        try:
            # UTC, not server-local: provider expiry dates are UTC facts and
            # local midnight would skew days_left by a day near boundaries.
            # days <= 0 is EXPIRED, not expiring: GitLab tokens are already
            # invalid ON expires_at, and a GitHub timestamp on today's date
            # dies within hours — red is the safe color for day zero.
            from datetime import date, datetime, timezone
            d = date.fromisoformat(str(exp)[:10])
            days = (d - datetime.now(timezone.utc).date()).days
            out["days_left"] = days
            out["state"] = ("expired" if days <= 0
                            else "expiring" if days <= TOKEN_WARN_DAYS
                            else "ok")
        except ValueError:
            out["state"] = "unknown"
    if out["auth_fail_count"] >= 1 and out["state"] != "expired":
        out["state"] = "auth_failing"
    return out


@app.get("/api/secrets/token")
async def has_stored_token(repo_key: str):
    """Token presence + probed expiry state — never the raw token.
    Backward compatible: `stored` keeps its original meaning (danger
    zone D3 contract). `siblings` lists OTHER wikis of the same repo
    holding their own token copy — the UI's apply-to-siblings
    disclosure. Present regardless of `stored` (a fresh branch may not
    have a row yet while an older branch does)."""
    _require_5part_repo_key(repo_key)
    store = _get_store()
    stored = await store.has_secret(repo_key, "token")
    meta = await store.get_secret_meta(repo_key, "token") if stored else None
    siblings = await store.secret_sibling_repo_keys(repo_key, "token")
    return {"stored": stored, "siblings": siblings, **_token_state(meta)}


@app.get("/api/secrets/attention")
async def secrets_attention():
    """Token-health attention feed (stats page). Read-only and additive:
    git tokens that are expiring/expired, plus the Claude OAuth token
    health row. Never includes token values or fingerprints."""
    store = _get_store()
    git_tokens = []
    try:
        for row in await store.list_secret_meta("token"):
            st = _token_state(row)
            if st["state"] in ("expiring", "expired", "auth_failing"):
                git_tokens.append({"repo_key": row["repo_key"], **st})
    except Exception:  # noqa: BLE001 — attention feed is best-effort
        pass
    claude = None
    try:
        cts = await store.get_claude_token_state()
        if cts:
            cts.pop("fingerprint", None)
            # Age of the CURRENT credential (fingerprint-scoped clock).
            # Setup tokens lasting ~1 year is an unverified convention —
            # the UI wording must say "by convention".
            try:
                from datetime import date, datetime, timezone
                first = str(cts.get("first_seen_at") or "")[:10]
                if first:
                    cts["age_days"] = (datetime.now(timezone.utc).date()
                                       - date.fromisoformat(first)).days
            except ValueError:
                pass
            claude = cts
    except Exception:  # noqa: BLE001
        claude = None
    return {"git_tokens": git_tokens, "claude_token": claude,
            "warn_days": TOKEN_WARN_DAYS}


@app.put("/api/secrets/token")
async def put_stored_token(body: _TokenPutBody, request: Request):
    """Encrypt + store the token at-rest under repo_key. Fail-closed
    when no PRELUDE_SECRET_KEY is configured (503). Rejects 4-part
    keys with 400 — Phase 4 E forbids legacy-shape writes."""
    _require_5part_repo_key(body.repo_key)
    from api import secret_store
    if not secret_store.is_enabled():
        raise HTTPException(
            status_code=503,
            detail=(
                "Token storage is disabled: server has no PRELUDE_SECRET_KEY "
                "configured. Set one at deploy time."
            ),
        )
    if not body.token:
        raise HTTPException(status_code=400, detail="token is required")
    ct = secret_store.encrypt(body.token)
    store = _get_store()

    # Siblings: other wikis of the SAME repo holding their own token copy
    # get the new value too (default on; only existing rows are updated).
    # ONE transactional write for primary + siblings (dual-review finding:
    # a mid-loop failure must never leave same-repo wikis split across
    # old/new credentials). The write also resets each row's probe
    # metadata — a replacement credential's expiry is unknown until the
    # probe below re-verifies it.
    siblings: list = []
    if body.apply_to_siblings:
        siblings = await store.secret_sibling_repo_keys(body.repo_key, "token")
    await store.put_secret_ct_many([body.repo_key, *siblings], "token", ct)

    # Audit the ACTION only — never the token value.
    await audit.record(store, action=audit.A.SECRET_STORE, request=request,
                       repo_key=body.repo_key, target="token",
                       detail={"name": "token",
                               "apply_to_siblings": body.apply_to_siblings,
                               "affected_count": 1 + len(siblings)})

    # Opportunistic expiry probe for immediate UI feedback (fail-open; the
    # same result is recorded on every sibling — it is the same token).
    probe = await _probe_token_on_put(store, body.repo_key, siblings, body.token)

    # Recovery linkage (token-expiry design, problem 1; danger zones D3/D10):
    # branch on the current job state — never resurrect terminal jobs.
    # Siblings received the same new credential, so each of them recovers
    # too (dual-review finding: a sibling's failed update otherwise waits
    # for the next cron tick). Reported per-key so the UI can disclose.
    recovery = await _token_recovery(store, body.repo_key)
    sibling_recovery = []
    for sib in siblings:
        r = await _token_recovery(store, sib)
        sibling_recovery.append({"repo_key": sib, **r})

    return {"stored": True, **probe, **recovery,
            "sibling_recovery": sibling_recovery}


async def _probe_token_on_put(store, repo_key: str, siblings: list,
                              token: str) -> dict:
    """PUT-time expiry probe. Fail-open (danger zone D3): any failure returns
    state 'unknown' and never blocks the request beyond the 5s probe cap."""
    import os as _os
    if _os.environ.get("PRELUDE_TOKEN_PROBE_DISABLED") == "1":
        return _token_state(await store.get_secret_meta(repo_key, "token"))
    try:
        from api.git_token_probe import probe_expiry
        from api.job_model import parse_repo_key as _prk, now_aware
        rt, ow, rp, _lg = _prk(repo_key)

        def _work():
            remote_url = None
            try:
                # Branch-aware clone dir (codex S3-S5 review #2): clones are
                # keyed by branch when one is known; the unbranched dir would
                # usually not exist, losing the GitLab host derivation.
                from api.wiki_fetch import clone_dir_for
                from api import wiki_storage as _ws
                import subprocess
                branch = None
                try:
                    branch = _ws.branch_for_key(repo_key)
                except Exception:  # noqa: BLE001
                    pass
                cd = clone_dir_for(rt, ow, rp, branch=branch)
                r = subprocess.run(["git", "-C", str(cd), "config", "--get",
                                    "remote.origin.url"], capture_output=True,
                                   text=True, timeout=3, check=False)
                remote_url = r.stdout.strip() or None
            except Exception:  # noqa: BLE001
                pass
            return probe_expiry(token, rt, remote_url)

        # ONE total deadline (codex S3-S5 review #1): the git lookup and the
        # HTTP probe must not stack their individual timeouts.
        expires_at, probe_error = await asyncio.wait_for(
            asyncio.to_thread(_work), timeout=6)
        now_iso = now_aware().isoformat()
        for rk in [repo_key, *siblings]:
            if probe_error is None:
                await store.set_secret_probe_meta(
                    rk, "token", expires_at=expires_at,
                    verified_at=now_iso, probe_error=None)
            else:
                prev = await store.get_secret_meta(rk, "token") or {}
                await store.set_secret_probe_meta(
                    rk, "token", expires_at=prev.get("expires_at"),
                    verified_at=prev.get("verified_at"),
                    probe_error=probe_error)
    except Exception:  # noqa: BLE001 — fail-open
        pass
    return _token_state(await store.get_secret_meta(repo_key, "token"))


async def _token_recovery(store, repo_key: str) -> dict:
    """After a token update, get the repo's updates moving again:
    - no wiki yet (onboarding first-save) → skipped_no_wiki
    - RUNNING / RATE_LIMITED job → waiting_active (never disturbed)
    - PENDING in backoff → retry_at cleared (woken); queued PENDING → waiting
    - nothing active → a fresh MANUAL STALE_UPDATE via the trigger path
    Fail-open: recovery problems degrade to 'unavailable', never a 5xx on
    the token save itself (danger zone D3)."""
    from api import wiki_storage as _ws
    try:
        if not _ws.branch_for_key(repo_key):
            return {"recovery_status": "skipped_no_wiki"}
    except _ws.BranchMetadataError as e:
        # Transient FS error — the wiki may well EXIST (dual-review
        # finding): report honestly instead of a silent "no wiki".
        return {"recovery_status": "unavailable",
                "recovery_detail": f"wiki metadata unreadable: {e}"[:160]}
    except Exception:  # noqa: BLE001
        return {"recovery_status": "skipped_no_wiki"}
    try:
        active = await store.get_active_jobs(JobType.STALE_UPDATE, repo_key)
        for j in active:
            if j.status in (JobStatus.RUNNING, JobStatus.RATE_LIMITED):
                return {"recovery_status": "waiting_active",
                        "recovery_job_id": j.job_id}
        for j in active:
            if j.status == JobStatus.PENDING:
                if await store.wake_pending_job(j.job_id):
                    return {"recovery_status": "woken",
                            "recovery_job_id": j.job_id}
                return {"recovery_status": "waiting_active",
                        "recovery_job_id": j.job_id}
        resp = await trigger_job(JobType.STALE_UPDATE.value,
                                 _TriggerBody(repo_key=repo_key, params={}),
                                 None)
        return {"recovery_status": "created",
                "recovery_job_id": resp.get("job_id")}
    except HTTPException as e:
        return {"recovery_status": "unavailable",
                "recovery_detail": str(e.detail)[:160]}
    except Exception as e:  # noqa: BLE001
        return {"recovery_status": "unavailable",
                "recovery_detail": str(e)[:160]}


@app.delete("/api/secrets/token")
async def delete_stored_token(repo_key: str, request: Request):
    """Remove the stored token for this repo_key. Rejects 4-part keys."""
    _require_5part_repo_key(repo_key)
    store = _get_store()
    removed = await store.delete_secret(repo_key, "token")
    await audit.record(store, action=audit.A.SECRET_DELETE, request=request,
                       repo_key=repo_key, target="token",
                       detail={"name": "token", "removed": removed})
    return {"deleted": removed}


# --- Branch canonicalization (Phase 4 E) ----------------------------------
# The FE needs the same 5-part repo_key the backend uses for jobs, secrets,
# and schedules — but it CANNOT compute one without canonicalizing the
# branch (default-branch resolution requires hitting the remote git server,
# which the FE shouldn't do). This endpoint runs the canonical resolver
# server-side and returns `{branch, repo_key}` so the FE never constructs
# the legacy 4-part shape.

class _BranchResolveBody(BaseModel):
    repo_type: str
    owner: str
    repo: str
    language: str = "en"
    # Empty / null means "resolve canonical default branch on the
    # remote / locally"; non-empty is taken as the explicit requested
    # branch (canonical resolver still validates it exists).
    branch: Optional[str] = None
    repo_url: Optional[str] = None
    local_path: Optional[str] = None
    # Token is used ONLY for the in-request ls-remote auth; it is NOT
    # persisted by this endpoint. Use `/api/secrets/token` PUT to persist.
    token: Optional[str] = None
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). Empty ⇒ whole-repo
    # identity (byte-identical to today). A non-empty subfolder folds into
    # the returned repo_key so the FE can match it against the project list
    # to detect collisions. This endpoint DOUBLES AS THE IDENTITY PROBE.
    subfolder: str = ""


@app.post("/api/branch/canonical")
async def resolve_branch_canonical(body: _BranchResolveBody):
    """Resolve the canonical branch + the 5-part repo_key for a repo.

    Phase 4 E: returns the same canonical (branch, 5-part repo_key)
    pair the backend would compute internally. The FE calls this so
    every client-side identity matches the server's — no 4-part keys
    are ever constructed by the browser. Migration-only, no
    backward-compat — calling without a resolvable branch is a 400.

    Subfolder-aware (P4): when `body.subfolder` is set, the returned
    `repo_key` folds the normalized scope into the identity segment, so the
    FE can match it against the project list to detect collisions (whole-repo
    vs subfolder, sibling subfolders). Empty ⇒ byte-identical to today.
    An unsafe subfolder (path traversal / absolute) is a 400.
    """
    from api.branch_resolve import (
        resolve_canonical_branch, BranchResolutionError,
    )
    from api.job_model import make_repo_key as _mk, normalize_subfolder as _norm
    try:
        canonical = resolve_canonical_branch(
            requested_branch=body.branch,
            repo_type=body.repo_type,
            repo_url=body.repo_url,
            local_path=body.local_path,
            token=body.token,
        )
    except BranchResolutionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        _norm(body.subfolder)  # validate (raises on unsafe ..,/abs,drive)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    repo_key = _mk(
        body.repo_type, body.owner, body.repo, body.language, canonical,
        body.subfolder,
    )
    # U14L-003: hand the NORMALIZED subfolder back so the client can use the
    # exact identity value (aliased inputs like './x/' otherwise leak the raw
    # form into URLs/handoff keys and split the identity).
    return {"branch": canonical, "repo_key": repo_key,
            "subfolder": _norm(body.subfolder)}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job_endpoint(job_id: str, request: Request = None):
    return await wiki_cancel(job_id, request)


from pydantic import BaseModel as _JobsBaseModel


class _TriggerBody(_JobsBaseModel):
    repo_key: str
    params: Optional[Dict[str, Any]] = None
    priority: Optional[str] = None  # "URGENT" | "HIGH" | "NORMAL"
    force_rebuild: bool = False  # purge all wiki artifacts before triggering


@app.post("/api/jobs/trigger/{job_type}")
async def trigger_job(job_type: str, body: _TriggerBody, http_request: Request = None):
    """Manually create a HIGH-priority MANUAL job for the requested type.

    Idempotent — if an active job already exists for
    `(job_type, repo_key, params_hash)`, returns the existing job_id.
    Different params for the same active `(job_type, repo_key)` →
    409 (same idempotency rule as `POST /api/wiki/generate`).

    `body.params` is merged on top of any saved schedule params for
    this `(job_type, repo_key)` so callers can do `Run now` without
    re-specifying every field. Body params win on conflict.
    """
    # Side-effect-import any handler the trigger may dispatch + the registry.
    import api.jobs.generate_wiki  # noqa: F401
    import api.jobs.stale_update   # noqa: F401
    import api.jobs.faq_maintenance  # noqa: F401
    from api.jobs import JOB_HANDLERS

    try:
        jt = JobType(job_type)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown job_type: {job_type!r}. Valid: "
                   f"{sorted(t.value for t in JobType)}",
        )

    if jt not in JOB_HANDLERS:
        raise HTTPException(
            status_code=400,
            detail=f"job_type {jt.value} has no registered handler.",
        )

    # Phase 4 E (no backward compat): the perimeter rejects legacy
    # 4-part `repo_key`. Internal callers (scheduler) always pass the
    # 5-part form post-migration; external callers must too.
    _require_5part_repo_key(body.repo_key)

    store = _get_store()

    # Pull saved schedule params if one exists for this (type, repo).
    schedules = await store.list_schedules()
    saved = next(
        (s for s in schedules
         if s.job_type == jt and s.repo_key == body.repo_key),
        None,
    )
    saved_params: dict = {}
    if saved is not None:
        try:
            saved_params = json.loads(saved.params or "{}")
        except Exception:
            saved_params = {}

    # Backstop: every job-type handler we have today needs at least
    # owner/repo/repo_type/language to do anything useful. Those are
    # fully derivable from repo_key — derive them once and inject if
    # the body+schedule didn't supply them, so a UI button that POSTs
    # only `{repo_key}` (AutoUpdateCard's Run now) gets a runnable
    # params dict instead of a Pydantic validation error 5 layers deep.
    derived: dict = {}
    try:
        rt, ow, rp, lg = parse_repo_key(body.repo_key)
        derived = {"repo_type": rt, "owner": ow, "repo": rp, "language": lg}
    except ValueError:
        # Malformed repo_key — let the handler surface the error.
        pass

    # Phase 4 (live demo finding): when the caller passed a 5-part
    # branch-aware repo_key but no `branch` in body / schedule / history
    # (e.g. AutoUpdateCard "Run now" with only `{repo_key}` after the
    # schedule was created without `params.branch`), recover the
    # human-readable branch from `generation.yaml` so the trigger
    # doesn't fail with "no resolvable branch". The hashed segment in
    # the 5-part key is one-way, but generation.yaml carries the raw
    # name. Best-effort: if recovery fails, the existing branch-check
    # below still surfaces a clear error.
    from api.job_model import _try_split_5part as _ts5
    if _ts5(body.repo_key) is not None:
        try:
            from api import wiki_storage as _ws_local
            recovered = _ws_local.branch_for_key(body.repo_key)
            if recovered:
                derived["branch"] = recovered
        except Exception:
            pass

    # `local_path` (and any other site-specific fields like
    # `excluded_dirs`, `custom_guidance`) are not derivable. Pull
    # them from the most-recent job for this repo_key — that job's
    # params were a complete request, so reusing them here gives
    # us the original onboarding context. Lowest precedence; later
    # sources overwrite.
    history_params: dict = {}
    history = await store.list_jobs(repo_key=body.repo_key, limit=1)
    if history:
        try:
            history_params = json.loads(history[0].params or "{}")
        except Exception:
            history_params = {}

    # For local repos: if local_path still missing, recover from generation.yaml.
    if not history_params.get("local_path"):
        from api.job_scheduler import _enrich_scheduled_params
        history_params = _enrich_scheduled_params(body.repo_key, history_params)

    # Precedence (highest → lowest): body > schedule > history > derived.
    merged_params = {
        **derived, **history_params, **saved_params, **(body.params or {}),
    }
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md): fold the (already-validated
    # at onboarding) subfolder into the effective repo_key so a scoped wiki's
    # retry/trigger targets its OWN identity, not the whole-repo one. Normalize
    # defensively (400 on a corrupt stored value); "" → pop so the persisted
    # job stays byte-identical to a pre-feature one.
    from api.job_model import normalize_subfolder as _norm_sub
    try:
        _sub = _norm_sub(merged_params.get("subfolder", ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if _sub:
        merged_params["subfolder"] = _sub
    else:
        merged_params.pop("subfolder", None)
    # Phase 3: ensure the canonical branch is present and the effective
    # repo_key reflects it. If the caller passed body.repo_key as the
    # legacy 4-part shape and the params resolve a branch, normalize the
    # repo_key to the 5-part form for downstream create_job.
    #
    # Phase 4 E: for STALE_UPDATE the canonical branch is already known
    # (params.branch from the schedule / job history). Skip the
    # network ls-remote round-trip and just rebuild the 5-part key from
    # `merged_params['branch']`. For GENERATE_WIKI we still re-resolve
    # because the user may have flipped branches in the regen modal.
    from api.job_model import _try_split_5part, make_repo_key as _mk
    effective_repo_key = body.repo_key
    if jt == JobType.STALE_UPDATE:
        sb = (merged_params.get("branch") or "").strip()
        if not sb:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"STALE_UPDATE for {body.repo_key!r} has no resolvable "
                    "branch (none in body params, saved schedule, or history). "
                    "Re-onboard the repo so its branch is recorded."
                ),
            )
        # The perimeter `_require_5part_repo_key` already rejects 4-part keys, so
        # this rebuild branch is defensive only. The 5-part key is trusted as-is
        # — its subfolder is hashed into the identity segment. STALE_UPDATE
        # subfolder SCOPING (params + storage) is handled in P6; here we neither
        # rebuild nor re-derive it. The force_rebuild purge below resolves the
        # dir straight from the (trusted) key, so it can never mis-scope.
        if _try_split_5part(body.repo_key) is None:
            try:
                rt, ow, rp, lg = parse_repo_key(body.repo_key)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail=f"Malformed repo_key: {body.repo_key!r}",
                )
            effective_repo_key = _mk(rt, ow, rp, lg, sb)
    if jt == JobType.GENERATE_WIKI:
        # Phase 3 D3: enforce canonical branch resolution (no
        # legacy-fallback per the migrate-not-backward-compat directive).
        from api.branch_resolve import (
            resolve_canonical_branch, BranchResolutionError,
        )
        try:
            canonical = resolve_canonical_branch(
                requested_branch=merged_params.get("branch"),
                repo_type=merged_params.get("repo_type", ""),
                repo_url=merged_params.get("repo_url"),
                local_path=merged_params.get("local_path"),
                token=merged_params.get("token"),
            )
        except BranchResolutionError as e:
            raise HTTPException(status_code=400, detail=str(e))
        merged_params["branch"] = canonical
        # `_mk` was imported above (top of effective_repo_key block).
        # Fold in the subfolder scope so a scoped GENERATE_WIKI retry rebuilds
        # its OWN 5-part key, not the whole-repo one.
        effective_repo_key = _mk(
            merged_params.get("repo_type", ""),
            merged_params.get("owner", ""),
            merged_params.get("repo", ""),
            merged_params.get("language", "en"),
            canonical,
            _sub,
        )
    # T1: never persist a token via this path. If one slipped in (body /
    # schedule / legacy history), encrypt+store under repo_key and strip
    # from params. Fail-closed if no encryption key is configured.
    #
    # Phase 4 E key-shape fix: store under `effective_repo_key` (the
    # 5-part branch-aware form computed above), NOT `body.repo_key`
    # which may be the legacy 4-part form. The handler reads back via
    # `job.repo_key` which is now the 5-part form — storing under the
    # 4-part form would miss on lookup and force re-prompting.
    _raw_tok = merged_params.pop("token", None)
    if _raw_tok:
        from api import secret_store
        if not secret_store.is_enabled():
            raise HTTPException(
                status_code=503,
                detail=(
                    "Token storage is disabled: server has no PRELUDE_SECRET_KEY "
                    "configured. Set one at deploy time to accept token-bearing "
                    "jobs. (Tokens are never stored in plaintext.)"
                ),
            )
        await store.put_secret_ct(
            effective_repo_key, "token", secret_store.encrypt(_raw_tok),
        )
    if "provider" not in merged_params:
        merged_params["provider"] = os.environ.get(
            "PRELUDE_DEFAULT_PROVIDER", "claude-code-subscription",
        )

    # force_rebuild: cancel any active job, purge the cache, then create fresh.
    # Also pop from merged_params in case it leaked in via body.params.
    # Phase 4 E key-shape fix: cancel/purge under the 5-part
    # `effective_repo_key`, not the (possibly 4-part) body.repo_key —
    # the active job to cancel was created under the 5-part key.
    merged_params.pop("force_rebuild", None)
    if body.force_rebuild:
        for active_job in await store.get_active_jobs(jt, effective_repo_key):
            try:
                await wiki_cancel(active_job.job_id, http_request)
            except Exception:
                pass
            # Force DB transition immediately so create_job doesn't see it as active
            try:
                from api.job_model import now_aware as _now_aware
                await store.transition(active_job.job_id, JobStatus.CANCELLED,
                                       completed_at=_now_aware())
            except Exception:
                pass
        from api.jobs.generate_wiki import _purge_repo_artifacts_by_key
        try:
            # Purge the dir resolved straight from the effective 5-part key, so
            # a scoped wiki purges its OWN dir and can never mis-scope (the
            # subfolder is hashed into the key — no re-derivation needed).
            await asyncio.to_thread(_purge_repo_artifacts_by_key,
                                     effective_repo_key)
        except Exception:
            pass  # malformed repo_key — let the handler surface the error

    priority_map = {
        "URGENT": Priority.URGENT,
        "HIGH":   Priority.HIGH,
        "NORMAL": Priority.NORMAL,
    }
    prio = priority_map.get((body.priority or "HIGH").upper(), Priority.HIGH)

    try:
        job = await store.create_job(
            job_type=jt,
            repo_key=effective_repo_key,  # Phase 3: branch-aware
            trigger=TriggerType.MANUAL,
            priority=prio,
            provider=merged_params["provider"],
            params=merged_params,
        )
    except IdempotencyConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "idempotency_conflict",
                "existing_job_id": exc.existing_job_id,
                "existing_params": _scrub_params_for_response(exc.existing_params or {}),
            },
        )
    await audit.record(store, action=audit.A.JOB_TRIGGER, request=http_request,
                       repo_key=effective_repo_key, target=job.job_id,
                       detail={"job_type": jt.value,
                               "force_rebuild": bool(body.force_rebuild)},
                       job_id=job.job_id)
    return {"job_id": job.job_id, "status": job.status.value.lower()}


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str, request: Request = None):
    """Manually re-queue a RATE_LIMITED job (skip the retry_at wait)."""
    store = _get_store()
    job = await store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != JobStatus.RATE_LIMITED:
        raise HTTPException(
            status_code=409,
            detail=f"Only RATE_LIMITED jobs can be resumed (status={job.status.value})",
        )
    try:
        await store.set_provider_available(job.provider)
        await store.transition(
            job_id, JobStatus.PENDING, priority=Priority.URGENT,
        )
    except Exception as exc:
        # PoisonPillError or other — surface as 409.
        raise HTTPException(status_code=409, detail=str(exc))
    await audit.record(store, action=audit.A.JOB_RESUME, request=request,
                       repo_key=job.repo_key, target=job_id, job_id=job_id)
    return {"status": "pending"}


# --- Schedule endpoints ---

@app.get("/api/schedules")
async def list_schedules():
    store = _get_store()
    rows = await store.list_schedules()
    return [
        {
            "id": s.id, "job_type": s.job_type.value, "repo_key": s.repo_key,
            "cron": s.cron, "enabled": s.enabled,
            "params": _scrub_params_for_response(
                json.loads(s.params) if isinstance(s.params, str) and s.params
                else (s.params or {})
            ),
            "last_fired": s.last_fired,
        }
        for s in rows
        # Repo-less system schedules (sentinel key) are surfaced via their
        # dedicated settings endpoints (/api/settings/auto-correction,
        # /api/settings/faq), not here — excluded so the UI's per-repo
        # schedule list stays wiki-shaped.
        if s.job_type.value not in ("CONFLICT_RECONCILE", "FAQ_MAINTENANCE")
    ]


from pydantic import BaseModel as _SchedBaseModel


class _SchedulePatch(_SchedBaseModel):
    cron: Optional[str] = None
    enabled: Optional[bool] = None


@app.delete("/api/schedules/{job_type}/{repo_key}")
async def delete_schedule(job_type: str, repo_key: str, request: Request = None):
    """Delete a schedule. 404 if no schedule exists for that
    (job_type, repo_key). Does not cancel in-flight jobs already
    created by the schedule. Phase 4 E: 4-part repo_keys are rejected
    (the perimeter is hard-cut to 5-part)."""
    _require_5part_repo_key(repo_key)
    store = _get_store()
    schedules = await store.list_schedules()
    target = next(
        (s for s in schedules
         if s.job_type.value == job_type and s.repo_key == repo_key),
        None,
    )
    if target is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    await store.delete_schedule(target.id)
    await audit.record(store, action=audit.A.SCHEDULE_DELETE, request=request,
                       repo_key=repo_key, target=str(target.id),
                       detail={"job_type": job_type})
    return {"status": "deleted"}


@app.put("/api/schedules/{job_type}/{repo_key}")
async def update_schedule(job_type: str, repo_key: str, patch: _SchedulePatch,
                          request: Request = None):
    # Phase 4 E (no backward compat): schedule writes MUST be branch-
    # aware. A 4-part legacy `repo_key` here would create a branchless
    # `job_schedules` row — exactly the kind of row the scheduler's
    # fire-time guard refuses to fire — so reject it at the perimeter.
    _require_5part_repo_key(repo_key)

    # Reject malformed cron at write time. The runtime path catches the
    # same errors and skips the slot, but a silent-success+never-fires
    # outcome is bad UX — the user typing in the UI deserves a 422.
    if patch.cron is not None:
        from croniter import croniter as _croniter
        try:
            _croniter(patch.cron)
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"error": "invalid_cron",
                        "cron": patch.cron, "message": str(exc)},
            )

    store = _get_store()
    try:
        jt = JobType(job_type)
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"unknown job_type {job_type!r}",
        )

    schedules = await store.list_schedules()
    target = next(
        (s for s in schedules
         if s.job_type.value == job_type and s.repo_key == repo_key),
        None,
    )

    # Upsert semantics. AutoUpdateCard's "Enable auto-update" click is
    # the first PUT for that (job_type, repo_key) — there's no existing
    # row to update. Treat the absence as "create" rather than 404,
    # provided the request contains enough to define a schedule.
    if target is None:
        if patch.cron is None and jt != JobType.STALE_UPDATE:
            raise HTTPException(
                status_code=400,
                detail=(
                    "no schedule exists for this (job_type, repo_key) "
                    "and no cron was supplied — create requires both"
                ),
            )
        from api.job_store import staggered_cron_for_key
        # Auto-assign a staggered daily time for STALE_UPDATE when no cron given.
        cron_to_use = patch.cron or staggered_cron_for_key(repo_key)
        await store.upsert_schedule(
            job_type=jt, repo_key=repo_key, cron=cron_to_use,
            enabled=True if patch.enabled is None else patch.enabled,
        )
        await audit.record(store, action=audit.A.SCHEDULE_UPSERT, request=request,
                           repo_key=repo_key,
                           detail={"job_type": job_type, "cron": cron_to_use,
                                   "created": True})
        return {"status": "created", "cron": cron_to_use, "auto_assigned": patch.cron is None}

    await store.update_schedule(
        target.id, cron=patch.cron, enabled=patch.enabled,
    )
    await audit.record(store, action=audit.A.SCHEDULE_UPSERT, request=request,
                       repo_key=repo_key, target=str(target.id),
                       detail={"job_type": job_type, "cron": patch.cron,
                               "enabled": patch.enabled})
    return {"status": "updated"}


@app.get("/api/cron/preview")
async def preview_cron(cron: str = Query(..., description="Cron expression to validate"),
                       tz: Optional[str] = Query(None, description="IANA timezone, default = PRELUDE_TIMEZONE")):
    """Validate a cron expression and return its next fire time + a
    human-readable description. Used by the UI's CronInput component
    to give users live feedback as they type.

    Returns:
      200 {valid: true, next_fire: <iso>, next_fire_in_seconds: <int>, description: <str>}
      200 {valid: false, error: <str>} (200, NOT 422 — the endpoint is a
          validator-as-a-service and the typed-and-still-typing UX
          doesn't want flashes of error toasts).
    """
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from croniter import croniter
    try:
        zone = ZoneInfo(tz) if tz else None
    except Exception:
        zone = None
    if zone is None:
        from api.job_model import system_tz
        zone = system_tz()

    now = datetime.now(tz=zone)
    try:
        it = croniter(cron, now)
        next_fire = it.get_next(datetime)
        if next_fire.tzinfo is None:
            next_fire = next_fire.replace(tzinfo=zone)
        delta = int((next_fire - now).total_seconds())
        # Best-effort human description: croniter doesn't ship one,
        # so synthesise a minimal one for common shapes; otherwise
        # echo the expression.
        return {
            "valid": True,
            "next_fire": next_fire.isoformat(),
            "next_fire_in_seconds": max(0, delta),
            "description": _human_cron(cron),
        }
    except Exception as exc:
        return {"valid": False, "error": str(exc)}


def _human_cron(cron: str) -> str:
    """Cheap human-readable description for the most common patterns.
    Falls back to echoing the expression when no template matches."""
    parts = cron.split()
    if len(parts) != 5:
        return cron
    minute, hour, dom, mon, dow = parts
    # 02:00 every day
    if dom == "*" and mon == "*" and dow == "*" and minute.isdigit() and hour.isdigit():
        return f"every day at {int(hour):02d}:{int(minute):02d}"
    # Hourly
    if minute.isdigit() and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"every hour at minute {int(minute)}"
    # Weekly
    days = {"0": "Sunday", "1": "Monday", "2": "Tuesday", "3": "Wednesday",
            "4": "Thursday", "5": "Friday", "6": "Saturday", "7": "Sunday"}
    if dom == "*" and mon == "*" and dow in days and minute.isdigit() and hour.isdigit():
        return f"every {days[dow]} at {int(hour):02d}:{int(minute):02d}"
    # Every N minutes
    if minute.startswith("*/") and hour == "*" and dom == "*" and mon == "*" and dow == "*":
        return f"every {minute[2:]} minutes"
    return cron


@app.get("/api/quota")
async def list_quota():
    """Provider-quota status for the UI banner.

    Returns ONLY currently-unavailable providers — healthy providers
    are omitted from the array. Empty array means everything is OK.
    Wire format per docs/SCHEDULER_UI.md §6 + QA_HANDOFF.md
    UI-Q1 resolution.
    """
    store = _get_store()
    rows = await store.list_unavailable_quotas()
    return [
        {"provider": q.provider, "available": False, "reset_at": q.reset_at}
        for q in rows
    ]


# Sensitive params keys that must never be serialized in API responses
# (defense-in-depth on top of the encrypted-store + strip-on-write path).
_SENSITIVE_PARAM_KEYS = ("token", "access_token", "password", "secret")


def _scrub_params_for_response(p: dict) -> dict:
    return {k: v for k, v in p.items() if k not in _SENSITIVE_PARAM_KEYS}


def _job_to_dict(job) -> dict:
    progress = JobProgress.from_json(job.progress)
    return {
        "job_id": job.job_id,
        "job_type": job.job_type.value,
        "repo_key": job.repo_key,
        "status": job.status.value,
        "trigger": job.trigger.value,
        "priority": int(job.priority),
        "provider": job.provider,
        "retry_count": job.retry_count,
        "requeue_count": job.requeue_count,
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "completed_at": job.completed_at,
        "retry_at": job.retry_at,
        # `params` is the dict the job was created with; the drawer's
        # ParamsSection reads this. Stored as a JSON string on the row
        # to keep the schema simple — surfaced as a parsed dict here
        # for consumer convenience. Defense-in-depth: scrub `token`
        # before serializing, so even if a legacy row still has one
        # (pre-Phase-2 startup migration handles that on init too) it
        # is never re-emitted by the API.
        "params": _scrub_params_for_response(
            json.loads(job.params) if job.params else {}
        ),
        "progress": {
            "steps_total": progress.steps_total,
            "steps_done": progress.steps_done,
            "current_step": progress.current_step,
            "pages_total": progress.pages_total,
            "pages_completed": progress.pages_completed,
            "pct": progress.pct,
        },
    }


# --- Repo-specific guidance (for wiki generation) ---

from pydantic import BaseModel as _GBaseModel
from api.wiki_guidance import (
    read_guidance_file, write_guidance_file, guidance_file_path, guidance_exists,
    MAX_GUIDANCE_BYTES,
)


class GuidanceSaveRequest(_GBaseModel):
    owner: str
    repo: str
    repo_type: str
    text: str
    # Wiki-identity dimensions (docs/SUBFOLDER_WIKI_DESIGN.md §8). Omitted →
    # legacy repo-level path (current behavior, byte-identical).
    branch: Optional[str] = None
    subfolder: str = ""


@app.get("/api/wiki/guidance")
async def wiki_guidance_get(owner: str, repo: str, repo_type: str,
                            branch: Optional[str] = None, subfolder: str = ""):
    """Read stored guidance for a wiki identity.

    `branch`/`subfolder` are optional: omitted → legacy repo-level path (current
    behavior); given → the identity path (whole-repo falls back to legacy).
    """
    if not (owner and repo and repo_type):
        raise HTTPException(status_code=400, detail="owner, repo, and repo_type required")
    from api.job_model import normalize_subfolder
    try:
        _sub_norm = normalize_subfolder(subfolder)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if _sub_norm and not branch:
        raise HTTPException(
            status_code=400,
            detail="subfolder requires branch (identity = branch + subfolder)")
    text = read_guidance_file(repo_type, owner, repo, branch, subfolder)
    path = str(guidance_file_path(repo_type, owner, repo, branch, subfolder))
    # `exists` reflects actual file presence (identity, or whole-repo legacy
    # fallback) — NOT bool(text), so a present-but-empty (cleared) file reports
    # exists=True and a legacy-fallback read isn't reported against an absent
    # identity path.
    exists = guidance_exists(repo_type, owner, repo, branch, subfolder)
    return {"text": text, "path": path, "exists": exists}


@app.post("/api/wiki/guidance")
async def wiki_guidance_save(body: GuidanceSaveRequest, request: Request = None):
    """Save stored guidance for a wiki identity.

    `branch`/`subfolder` omitted → legacy repo-level path (current behavior).
    """
    if not (body.owner and body.repo and body.repo_type):
        raise HTTPException(status_code=400, detail="owner, repo, and repo_type required")
    if len(body.text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
        raise HTTPException(status_code=400, detail=f"Guidance exceeds {MAX_GUIDANCE_BYTES} bytes")
    from api.job_model import normalize_subfolder
    try:
        _sub_norm = normalize_subfolder(body.subfolder)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if _sub_norm and not body.branch:
        raise HTTPException(
            status_code=400,
            detail="subfolder requires branch (identity = branch + subfolder)")
    try:
        path = write_guidance_file(body.repo_type, body.owner, body.repo, body.text,
                                   branch=body.branch, subfolder=body.subfolder)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save: {e}")
    await audit.record(store=_get_store(), action=audit.A.GUIDANCE_SAVE,
                       request=request, target=f"{body.owner}/{body.repo}",
                       detail={"owner": body.owner, "repo": body.repo,
                               "repo_type": body.repo_type,
                               "branch": body.branch, "subfolder": body.subfolder,
                               "bytes": len(body.text.encode("utf-8"))})
    return {"status": "saved", "path": str(path), "bytes": len(body.text.encode("utf-8"))}


class GuidanceRegenerateRequest(_GBaseModel):
    owner: str
    repo: str
    repo_type: str
    language: str = "en"
    local_path: Optional[str] = None
    repo_url: Optional[str] = None
    branch: Optional[str] = None
    token: Optional[str] = None
    text: str                                   # new guidance (may be empty)
    provider: str = "claude-code-subscription"
    model: str = "sonnet"
    # Tier-driven (replaces the old is_comprehensive / deep_mode).
    # Default "large" reproduces today's WebService generation shape.
    tier: str = "large"
    page_count: Optional[str] = None


@app.post("/api/wiki/guidance/regenerate")
async def wiki_guidance_regenerate(body: GuidanceRegenerateRequest,
                                   request: Request = None):
    """Save guidance + archive existing cache + start a fresh generation job."""
    if len(body.text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
        raise HTTPException(status_code=400, detail=f"Guidance exceeds {MAX_GUIDANCE_BYTES} bytes")

    # Phase 3: resolve the CANONICAL branch so archive + the fresh job both
    # target the 5-part branch-keyed dir (never a branchless 4-part dir).
    from api.branch_resolve import resolve_canonical_branch, BranchResolutionError
    try:
        canonical_branch = resolve_canonical_branch(
            requested_branch=body.branch,
            repo_type=body.repo_type,
            repo_url=body.repo_url,
            local_path=body.local_path,
            token=body.token,
        )
    except BranchResolutionError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # 1) Cancel any in-flight job for this repo
    cancelled_jobs: List[str] = []
    from api.wiki_generator import _jobs
    for jid, j in list(_jobs.items()):
        if j.owner == body.owner and j.repo == body.repo and j.language == body.language and j.status.value in ("pending", "fetching_repo", "embedding", "determining_structure", "generating_pages"):
            try:
                await cancel_job(jid)
                cancelled_jobs.append(jid)
            except Exception as e:
                logger.warning(f"Cancel of {jid} failed: {e}")

    # 2) Archive current cache (move aside, prune to 10) — branch-aware
    archive_path = await asyncio.to_thread(
        wiki_storage.archive_wiki, body.owner, body.repo, body.repo_type, body.language,
        canonical_branch,
    )

    # 3) Save new guidance to disk (text may be empty — that means "clear it")
    guidance_file_saved = None
    try:
        saved = write_guidance_file(body.repo_type, body.owner, body.repo, body.text or "")
        guidance_file_saved = str(saved)
    except Exception as e:
        logger.warning(f"Could not write guidance file: {e}")

    # 4) Start a fresh generation job with the new guidance
    gen_req = WikiGenerateRequest(
        owner=body.owner,
        repo=body.repo,
        repo_type=body.repo_type,
        repo_url=body.repo_url,
        local_path=body.local_path,
        branch=canonical_branch,
        token=body.token,
        provider=body.provider,
        model=body.model,
        language=body.language,
        tier=body.tier,
        page_count=body.page_count,
        custom_guidance=body.text or None,
    )
    new_job_id = await start_generation(gen_req)
    try:
        _regen_key = make_repo_key(body.repo_type, body.owner, body.repo,
                                   body.language, canonical_branch)
    except Exception:
        _regen_key = None
    await audit.record(store=_get_store(), action=audit.A.GUIDANCE_REGENERATE,
                       request=request, repo_key=_regen_key, target=new_job_id,
                       detail={"tier": body.tier, "branch": canonical_branch,
                               "archived": bool(archive_path)},
                       job_id=new_job_id)
    return {
        "job_id": new_job_id,
        "cancelled_jobs": cancelled_jobs,
        "archive_path": archive_path,
        "guidance_file": guidance_file_saved,
    }


# --- Wiki Lookup API (for external consumers: Claude Code skills, MCP servers) ---

from fastapi.responses import PlainTextResponse
from api import wiki_storage as _ws
from api.job_model import parse_repo_key as _parse_repo_key


def _parse_wiki_key(key: str) -> tuple:
    """Parse a wiki key — delegates to the canonical parse_repo_key.

    Returns the 4-tuple (repo_type, owner, repo, language) for both legacy
    4-part and new 5-part keys. For 5-part keys the branch_id is dropped;
    callers that need branch-aware lookups should use `_parse_wiki_key_branch`.
    """
    try:
        return _parse_repo_key(key)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid wiki key. Expected 'repo_type__owner__repo__language' or 5-part branch-aware key, got: {key}",
        )


def _parse_wiki_key_branch(key: str) -> tuple:
    """Parse a wiki key + recover the human-readable branch from disk.

    Returns (repo_type, owner, repo, language, branch).

    Phase 4 E (no backward compat): the key MUST be the 5-part
    branch-aware form. A 4-part legacy key is rejected with 400 —
    there is no silent fallback to the legacy storage path because
    that would be exactly the aliasing branch-as-identity forbids.

    Fail-closed: if the key is 5-part but the human-readable branch
    cannot be recovered (missing or unparseable generation.yaml),
    raise a 404 instead of returning `branch=None`.

    Status mapping:
      - 4-part key: 400 (forbidden shape).
      - 5-part key, definitive miss (storage dir / generation.yaml
        absent, file parses but has no branch field, or file is
        unparseable YAML): 404.
      - 5-part key, transient FS error (PermissionError, OSError on
        the read): 503.
    """
    from api.job_model import _try_split_5part
    from api.wiki_storage import BranchMetadataError
    rt, ow, rp, lg = _parse_wiki_key(key)
    if _try_split_5part(key) is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"wiki key must be the 5-part branch-aware form "
                f"`type__owner__repo__b-<hex>__lang`; got {key!r}. "
                "Use /api/branch/canonical or /api/wiki/lookup/list to "
                "obtain the right key."
            ),
        )
    try:
        branch = _ws.branch_for_key(key)
    except BranchMetadataError as e:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Wiki branch metadata is temporarily unreadable for "
                f"{key}: {e}. Retry, or check server filesystem health."
            ),
        )
    if not branch:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Wiki not found or branch metadata missing: {key}. "
                "Re-onboard the repository to regenerate the wiki for "
                "the requested branch."
            ),
        )
    return rt, ow, rp, lg, branch


@app.get("/api/wiki/lookup/resolve")
async def wiki_lookup_resolve(
    request: Request,
    repo: str = Query(..., description="Repository name (e.g. 'myrepo')"),
    branch: str = Query(..., description="Branch name (the wiki's branch identity)"),
    subfolder: str = Query(
        "",
        description="Subfolder scope. Empty (default) resolves the WHOLE-REPO "
        "wiki; a non-empty value resolves that subfolder-scoped wiki. This keeps "
        "a whole-repo wiki and a subfolder wiki of the same repo+branch disjoint "
        "(otherwise both match → 409).",
    ),
):
    """Resolve a repo name + branch (+ optional subfolder) to a 5-part wiki key.

    Returns the key usable with all /api/wiki/lookup/* endpoints.
    404 if no wiki has been generated for that repo+branch(+subfolder).
    409 if multiple keys match (ambiguous).
    """
    matches = _ws.find_key_by_repo_branch(repo, branch, subfolder)
    from api import analytics as _an
    if not matches:
        await _an.record(event_type=_an.E.WIKI_RESOLVE, request=request,
                         branch=branch, subfolder=subfolder,
                         outcome="not_found", count_value=0,
                         detail={"repo": repo})
        raise HTTPException(
            status_code=404,
            detail=f"No wiki found for repo={repo!r} branch={branch!r} "
                   f"subfolder={subfolder!r}",
        )
    if len(matches) > 1:
        await _an.record(event_type=_an.E.WIKI_RESOLVE, request=request,
                         branch=branch, subfolder=subfolder,
                         outcome="ambiguous", count_value=len(matches),
                         detail={"repo": repo})
        raise HTTPException(
            status_code=409,
            detail={"message": "Ambiguous: multiple keys match", "keys": matches},
        )
    await _an.record(event_type=_an.E.WIKI_RESOLVE, request=request,
                     repo_key=matches[0], branch=branch, subfolder=subfolder,
                     outcome="ok", count_value=1)
    return {"key": matches[0]}


@app.get("/api/wiki/lookup/list")
async def wiki_lookup_list_all(request: Request):
    """List all wikis available on this server.

    Phase 3/4: each branch of a repo is a distinct entry. Entries from
    branch-aware (5-part) storage dirs carry `branch_id` and `branch`
    fields; legacy 4-part entries carry `branch_id=null, branch=null`.
    """
    from api import analytics as _an
    wikis = _ws.list_all_wikis()
    await _an.record(event_type=_an.E.CATALOG_LISTED, request=request,
                     outcome="ok", count_value=len(wikis))
    return {"wikis": wikis}


@app.get("/api/wiki/lookup/list/{key}")
async def wiki_lookup_list(key: str, request: Request):
    """
    Get the wiki index for a specific wiki key.
    Returns the structure (titles, descriptions, page ids, packages) without page content.

    Phase 3/4: key may be the legacy 4-part `repo_type__owner__repo__language`
    OR the 5-part branch-aware `repo_type__owner__repo__b-<hex>__language`.
    The 5-part variant resolves to the (repo, branch)-specific storage dir.
    """
    from api import analytics as _an
    repo_type, owner, repo, language, branch = _parse_wiki_key_branch(key)
    # The subfolder is folded into the key's identity hash and is NOT recoverable
    # from the branch alone; recover it from generation.yaml so a subfolder-scoped
    # wiki resolves to its OWN dir. Without this, read_manifest defaults
    # subfolder='' → the whole-repo dir → 404, and the skill can't pull the wiki.
    subfolder = _ws.subfolder_for_key(key)
    manifest = _ws.read_manifest(owner, repo, repo_type, language, branch, subfolder)
    if not manifest:
        await _an.record(event_type=_an.E.MANIFEST_DELIVERED, request=request,
                         repo_key=key, branch=branch, subfolder=subfolder,
                         outcome="not_found", count_value=0)
        raise HTTPException(status_code=404, detail=f"Wiki not found: {key}")
    pages = (manifest.get("wiki_structure") or {}).get("pages") or []
    await _an.record(event_type=_an.E.MANIFEST_DELIVERED, request=request,
                     repo_key=key, branch=branch, subfolder=subfolder,
                     outcome="ok", count_value=len(pages))
    return manifest


@app.get("/api/wiki/lookup/page/{key}/{page_id}", response_class=PlainTextResponse)
async def wiki_lookup_page(key: str, page_id: str, request: Request):
    """
    Get a single page's markdown content by wiki key and page id.
    Returns raw markdown (text/markdown content type).

    Phase 3/4: branch-aware when the key is the 5-part form.

    NOTE: a page DELIVERY is not a page READ — the skill reports actual use
    via context.used events; this server-observed event only measures
    delivery (docs/STATISTICS_SPEC.md evidence classes).
    """
    from api import analytics as _an
    repo_type, owner, repo, language, branch = _parse_wiki_key_branch(key)
    subfolder = _ws.subfolder_for_key(key)  # subfolder wikis: resolve the scoped dir (else 404)
    content = _ws.read_page(owner, repo, repo_type, language, page_id, branch, subfolder)
    if content is None:
        await _an.record(event_type=_an.E.PAGE_DELIVERED, request=request,
                         repo_key=key, page_id=page_id, branch=branch,
                         subfolder=subfolder, outcome="not_found")
        raise HTTPException(status_code=404, detail=f"Page not found: {page_id}")
    await _an.record(event_type=_an.E.PAGE_DELIVERED, request=request,
                     repo_key=key, page_id=page_id, branch=branch,
                     subfolder=subfolder, outcome="ok",
                     bytes_value=len(content.encode("utf-8")))
    return PlainTextResponse(content=content, media_type="text/markdown")


@app.get("/api/wiki/lookup/search/{key}")
async def wiki_lookup_search(
    key: str,
    request: Request,
    q: str = Query(..., description="Search query"),
    limit: int = Query(20, description="Max results"),
):
    """
    Search across all page .md files in a wiki.
    Returns a list of matches with snippets, sorted by match count.

    Phase 3/4: branch-aware when the key is the 5-part form.
    """
    from api import analytics as _an
    repo_type, owner, repo, language, branch = _parse_wiki_key_branch(key)
    subfolder = _ws.subfolder_for_key(key)  # subfolder wikis: resolve the scoped dir (else empty)
    results = _ws.search_pages(
        owner, repo, repo_type, language, q,
        max_results=limit, branch=branch, subfolder=subfolder,
    )
    # Server-observed search demand (zero-result searches = coverage gaps).
    await _an.record(event_type=_an.E.SEARCH_SERVED, request=request,
                     repo_key=key, branch=branch, subfolder=subfolder,
                     outcome="ok", count_value=len(results),
                     detail={"query": q[:1024]})
    return {"query": q, "results": results, "total": len(results)}


# ---------------------------------------------------------------------------
# Conflict feedback intake + read (see docs/CONFLICT_FEEDBACK_DESIGN.md).
# A report is an UNTRUSTED hint: this layer only persists; the nightly
# reconcile job re-verifies against source. Open-with-caps by default.
# ---------------------------------------------------------------------------

from api.conflict_model import ConflictCapExceeded as _ConflictCapExceeded
from api.conflict_model import MAX_FIELD_LEN as _CONFLICT_MAX_FIELD_LEN
from api.conflict_model import is_safe_page_id as _is_safe_page_id


class _ConflictReport(BaseModel):
    # Identity: a 5-part `key` OR (`repo` + `branch`). repo+branch is
    # authoritative (server-resolved) so a keyless/universal skill works.
    key: Optional[str] = None
    repo: Optional[str] = None
    branch: Optional[str] = None
    # Subfolder scope, used ONLY with repo+branch (the key already encodes it).
    # None (absent) → match any scope (legacy callers, unchanged). "" → whole-repo
    # ONLY. "<x>" → that subfolder ONLY. Disambiguates a whole-repo wiki from a
    # subfolder wiki of the same repo+branch (otherwise both match → 409).
    subfolder: Optional[str] = None
    page_id: str = Field(..., max_length=512)
    wiki_claim: str = Field(..., max_length=_CONFLICT_MAX_FIELD_LEN)
    source_truth: Optional[str] = Field(None, max_length=_CONFLICT_MAX_FIELD_LEN)
    source_ref: Optional[str] = Field(None, max_length=512)
    note: Optional[str] = Field(None, max_length=_CONFLICT_MAX_FIELD_LEN)
    reported_at: Optional[str] = None


def _conflict_intake_gate(request: Request) -> None:
    """Open-with-caps gate. A deployment may fully disable intake
    (PRELUDE_CONFLICT_INTAKE_DISABLED) or require a shared token
    (PRELUDE_CONFLICT_TOKEN, sent as X-Prelude-Conflict-Token)."""
    if os.environ.get("PRELUDE_CONFLICT_INTAKE_DISABLED", "").lower() in (
        "1", "true", "yes",
    ):
        raise HTTPException(status_code=503,
                            detail="Conflict intake is disabled on this server.")
    expected = os.environ.get("PRELUDE_CONFLICT_TOKEN")
    if expected and request.headers.get("X-Prelude-Conflict-Token") != expected:
        raise HTTPException(status_code=401,
                            detail="Invalid or missing conflict token.")


def _conflict_to_dict(c) -> dict:
    return {
        "id": c.id, "repo_key": c.repo_key, "page_id": c.page_id,
        "status": c.status.value, "wiki_claim": c.wiki_claim,
        "source_truth": c.source_truth, "source_ref": c.source_ref,
        "note": c.note, "seen_count": c.seen_count,
        "created_at": c.created_at, "updated_at": c.updated_at,
        "first_seen_at": c.first_seen_at,
        "last_seen_at": c.last_seen_at, "last_processed_at": c.last_processed_at,
        "processing_job_id": c.processing_job_id,
        "resolution": c.resolution,
    }


@app.post("/api/wiki/conflicts")
async def report_wiki_conflict(body: _ConflictReport, request: Request):
    """Report a wiki<->source conflict (untrusted hint). Persists only.

    Identity: `key` (5-part) OR `repo`+`branch` (server resolves the canonical
    key; repo+branch wins on disagreement). Status mapping: 400 malformed /
    no identity, 404 no wiki or page missing, 409 ambiguous repo+branch,
    429 pending cap exceeded.
    """
    import hashlib
    _conflict_intake_gate(request)

    # page_id is reporter-controlled and later resolved to a file path; reject
    # anything that could escape the pages directory (path-traversal guard).
    if not _is_safe_page_id(body.page_id):
        raise HTTPException(status_code=400, detail="Invalid page_id.")

    # 1. Resolve the canonical 5-part key (repo+branch is authoritative).
    if body.repo and body.branch:
        matches = _ws.find_key_by_repo_branch(body.repo, body.branch, body.subfolder)
        if not matches:
            raise HTTPException(
                status_code=404,
                detail=f"No wiki found for repo={body.repo!r} branch={body.branch!r} "
                       f"subfolder={body.subfolder!r}",
            )
        if len(matches) > 1:
            raise HTTPException(
                status_code=409,
                detail={"message": "Ambiguous: multiple keys match", "keys": matches},
            )
        resolved_key = matches[0]
    elif body.key:
        resolved_key = body.key
    else:
        raise HTTPException(
            status_code=400,
            detail="Provide either `key` or both `repo` and `branch`.",
        )

    # 2. Validate the key + recover (rt, ow, rp, lg, branch) fail-closed.
    repo_type, owner, repo, language, branch = _parse_wiki_key_branch(resolved_key)
    # Subfolder is folded into the key hash and NOT recoverable from the
    # branch alone — omitting it recomputed the WHOLE-REPO dir and 404'd
    # every conflict report from a subfolder-scoped wiki (live finding
    # 2026-07-03: two real agent conflict reports silently lost to
    # fail-open on a subfolder wiki).
    subfolder = _ws.subfolder_for_key(resolved_key)

    # 3. Page must exist; hash current content for change-detection.
    content = _ws.read_page(owner, repo, repo_type, language, body.page_id,
                            branch, subfolder)
    if content is None:
        raise HTTPException(
            status_code=404,
            detail=f"Page not found: {body.page_id!r} (wiki {resolved_key})",
        )
    page_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]

    # 4. Persist (atomic upsert + dedup + caps).
    store = _get_store()
    try:
        conflict, was_new = await store.report_conflict(
            repo_key=resolved_key, page_id=body.page_id,
            wiki_claim=body.wiki_claim, source_truth=body.source_truth,
            source_ref=body.source_ref, note=body.note, page_hash=page_hash,
        )
    except _ConflictCapExceeded as e:
        raise HTTPException(
            status_code=429,
            detail=f"Conflict queue full ({e.scope} cap {e.limit}); try later.",
        )
    # Server-observed conflict.reported is the AUTHORITATIVE headline count
    # (the skill's client event is a correlated hint, not evidence).
    from api import analytics as _an
    await _an.record(event_type=_an.E.CONFLICT_REPORTED, request=request,
                     repo_key=resolved_key, page_id=body.page_id,
                     conflict_id=conflict.id,
                     detail={"was_new": bool(was_new)})

    # Six-point P2 (codex verdict A>B>C): FAQ-targeted conflicts mark their
    # cluster AT REPORT TIME — the nightly 02:20 FAQ run then fixes them
    # within ~24h instead of waiting for the 03:30 reconcile handoff first
    # (worst case was ~46h). Best-effort + idempotent; runs for DUPLICATE
    # reports too so a prior FAQ-side failure gets retried (codex). The
    # reconcile job keeps the same handoff as repair/backfill and owns all
    # terminal resolutions.
    if body.page_id.startswith("prelude-faq__"):
        try:
            from api.faq_store import FAQStore as _FS
            from api.faq_store import faq_db_exists as _fde
            if _fde():
                _slug = body.page_id[len("prelude-faq__"):]
                _fs = await asyncio.to_thread(_FS)
                if _slug in ("index", "rankings"):
                    await _fs.set_rerender_needed(resolved_key, True)
                else:
                    _cl = await _fs.get_cluster_by_slug(resolved_key, _slug)
                    if _cl is not None and conflict.id not in json.loads(
                            _cl["pending_conflict_ids"] or "[]"):
                        await _fs.add_regen_reason(_cl["id"], "conflict",
                                                   conflict_id=conflict.id)
        except Exception as _faq_e:  # noqa: BLE001 — reconcile backfills
            logger.warning(f"report-time FAQ conflict handoff failed "
                           f"(#{conflict.id}, reconcile will backfill): {_faq_e}")

    # Audit only NEW conflicts — duplicate reports are deduped/capped at intake
    # and would otherwise dominate the ledger (external skill clients).
    if was_new:
        await audit.record(store, action=audit.A.CONFLICT_REPORT, request=request,
                           repo_key=resolved_key, target=conflict.page_id,
                           detail={"page_id": conflict.page_id,
                                   "fingerprint": conflict.fingerprint})
    return {
        "id": conflict.id, "key": resolved_key, "page_id": conflict.page_id,
        "status": conflict.status.value, "was_new": was_new,
        "seen_count": conflict.seen_count, "fingerprint": conflict.fingerprint,
    }


@app.get("/api/wiki/conflicts")
async def wiki_conflicts_global(
    request: Request,
    status: Optional[str] = Query(None),
    limit: int = Query(500, ge=1, le=2000),
):
    """Global conflict list across all wikis (Activity → Conflicts tab).

    Gated like the audit ledger. Existing `list_conflicts` already lists
    globally when `repo_key` is omitted.
    """
    _diag_gate(request)
    store = _get_store()
    rows = await store.list_conflicts(repo_key=None, status=status, limit=limit)
    return {"count": len(rows),
            "conflicts": [_conflict_to_dict(c) for c in rows]}


@app.get("/api/wiki/conflicts/summary")
async def wiki_conflicts_summary(request: Request,
                                 key: Optional[str] = Query(None)):
    """Counts per status — global, or scoped to one 5-part wiki key."""
    _diag_gate(request)
    if key:
        _require_5part_repo_key(key)
    store = _get_store()
    return {"key": key, "counts": await store.conflict_summary(key)}


@app.get("/api/wiki/conflicts/{key}")
async def wiki_conflicts_list(key: str, request: Request,
                              status: Optional[str] = Query(None)):
    """List conflicts for a 5-part wiki key, optionally filtered by status.

    Gated like the audit ledger (Codex Q1): conflict rows carry untrusted
    reporter-supplied text. Browser reaches it via the token-injecting proxy.
    """
    _diag_gate(request)
    _require_5part_repo_key(key)
    store = _get_store()
    rows = await store.list_conflicts(repo_key=key, status=status)
    return {"key": key, "count": len(rows),
            "conflicts": [_conflict_to_dict(c) for c in rows]}


@app.get("/api/audit")
async def get_audit_log(
    request: Request,
    repo_key: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    since: Optional[str] = Query(None),
    before_id: Optional[int] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
):
    """Read the audit ledger, newest first (see docs/AUDIT_LOG_DESIGN.md).

    Token-gated like /api/diagnostics (PRELUDE_DIAG_TOKEN → PRELUDE_CONFLICT_TOKEN;
    open in dev when neither is set). The browser reaches this through the
    token-injecting Next route proxy, so it never holds the token itself.
    Read-only; `detail` is already secret-free by construction.
    """
    _diag_gate(request)
    if repo_key:
        _require_5part_repo_key(repo_key)
    store = _get_store()
    entries = await store.list_audit(repo_key=repo_key, action=action,
                                     since=since, before_id=before_id, limit=limit)
    next_before = entries[-1]["id"] if len(entries) == limit and entries else None
    return {"count": len(entries), "entries": entries,
            "next_before_id": next_before}


# --- Analytics intake (skill usage telemetry) --------------------------------
# Open-with-caps like conflict intake (every skill user must be able to report;
# no token). Contract: docs/STATISTICS_SPEC.md §2. All heavy validation +
# idempotency lives in analytics_store; these endpoints are thin adapters.
# Telemetry must NEVER break an agent: contract violations return 4xx (client
# bugs should surface in tests), but unexpected storage failures return 200
# with accepted=false — the skill treats intake as fire-and-forget.

from api.analytics_store import (  # noqa: E402
    ActiveCapExceeded as _ActiveCapExceeded,
    AnalyticsStore as _AnalyticsStore,
    DuplicateEventConflict as _DupEventConflict,
    EventValidationError as _EventValidationError,
    InteractionConflict as _InteractionConflict,
)


def _get_analytics_store():
    """Singleton AnalyticsStore on app.state (same pattern as _get_store)."""
    store = getattr(app.state, "analytics_store", None)
    if store is None:
        store = _AnalyticsStore()
        app.state.analytics_store = store
    return store


# Fixed-window per-IP intake rate limit (in-memory; internal scale).
_analytics_rate: Dict[str, tuple] = {}


def _client_ip_for_rate_limit(request: Request) -> str:
    """Rate-limit key behind the single-ingress frontend proxy.

    Behind the co-located Next proxy every request's socket peer is
    loopback, which would collapse ALL clients into one shared budget.
    Trust X-Forwarded-For ONLY when the socket peer is loopback (the
    trusted in-container / same-host proxy) and take the LAST hop: the
    trusted proxy APPENDS the address it actually received the request
    from, so the last entry is the real client no matter how many forged
    entries the client prepended. (First-hop would be attacker-chosen
    under append-style proxies — codex anti-spoofing review,
    docs/SINGLE_INGRESS_IMPL.md S3.) A client talking to the backend
    directly cannot spoof either: its socket peer is not loopback, so
    the header is ignored entirely."""
    peer = request.client.host if request.client else "unknown"
    if peer in ("127.0.0.1", "::1", "localhost"):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            last = xff.split(",")[-1].strip()
            if last:
                return last
    return peer


def _analytics_intake_gate(request: Request, cost: int = 1) -> None:
    """503 when disabled; 429 (+Retry-After) over the per-IP EVENT budget.

    `cost` = number of events this request carries, so a 50-event batch
    consumes 50 units — the limit is events/minute, not requests/minute
    (codex review #7). NOTE: the window state is per-process; this deployment
    runs a single backend process.
    """
    if os.environ.get("PRELUDE_ANALYTICS_INTAKE_DISABLED", "").lower() in (
        "1", "true", "yes",
    ):
        raise HTTPException(status_code=503,
                            detail="Analytics intake is disabled on this server.")
    try:
        limit = int(os.environ.get("PRELUDE_ANALYTICS_MAX_EVENTS_PER_MINUTE",
                                   "600"))
    except ValueError:
        limit = 600
    ip = _client_ip_for_rate_limit(request)
    import time as _time
    window = int(_time.time() // 60)
    prev_window, count = _analytics_rate.get(ip, (window, 0))
    if prev_window != window:
        count = 0
    if count + cost > limit:
        raise HTTPException(status_code=429,
                            detail="Analytics intake rate limit exceeded.",
                            headers={"Retry-After": "60"})
    _analytics_rate[ip] = (window, count + cost)


async def _analytics_body(request: Request) -> dict:
    """Read + parse the JSON body with the 64KiB request cap (413/422)."""
    try:
        max_bytes = int(os.environ.get("PRELUDE_ANALYTICS_MAX_REQUEST_BYTES",
                                       "65536"))
    except ValueError:
        max_bytes = 65536
    raw = await request.body()
    if len(raw) > max_bytes:
        raise HTTPException(status_code=413,
                            detail=f"Request exceeds {max_bytes} bytes.")
    try:
        body = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=422, detail="Body must be JSON.")
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Body must be a JSON object.")
    return body


def _analytics_storage_unavailable(exc: Exception):
    logger.warning(f"analytics intake storage failure (fire-and-forget): {exc}")
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=200,
                        content={"accepted": False,
                                 "error": "storage_unavailable"})


@app.post("/api/analytics/interactions/start")
async def analytics_interaction_start(request: Request):
    """Open an interaction. The CLIENT generates interaction_id (uuid) — the
    server honors it (offline-resilient by construction), never allocates."""
    _analytics_intake_gate(request)
    body = await _analytics_body(request)
    store = _get_analytics_store()
    # Backpressure: active-interactions-per-installation cap, enforced INSIDE
    # the store's write transaction (no check-then-act race — codex review #8).
    try:
        cap = int(os.environ.get(
            "PRELUDE_ANALYTICS_MAX_ACTIVE_INTERACTIONS_PER_INSTALLATION",
            "100"))
    except ValueError:
        cap = 100
    try:
        result = await store.record_start(body, max_active=cap)
    except _EventValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except (_InteractionConflict, _DupEventConflict) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except _ActiveCapExceeded:
        raise HTTPException(
            status_code=429,
            detail="Too many active interactions for this installation.",
            headers={"Retry-After": "3600"})
    except Exception as e:
        return _analytics_storage_unavailable(e)
    from fastapi.responses import JSONResponse
    from api.analytics_store import now_utc as _now_utc
    try:
        answer_cap = int(os.environ.get("PRELUDE_ANALYTICS_MAX_ANSWER_CHARS",
                                        "2000"))
    except ValueError:
        answer_cap = 2000
    return JSONResponse(
        status_code=200 if result["duplicate"] else 201,
        content={**result, "server_time": _now_utc(),
                 "limits": {"event_bytes": 65536, "answer_chars": answer_cap}})


@app.post("/api/analytics/interactions/{interaction_id}/events")
async def analytics_interaction_events(interaction_id: str, request: Request):
    """Append event(s). Accepts one event object or {events: [1..50]};
    batches are transactional (a malformed batch ingests nothing)."""
    # Disabled-check + body parse first, THEN charge the rate budget by the
    # number of events carried (the limit is events/min, not requests/min).
    _analytics_intake_gate(request, cost=0)
    body = await _analytics_body(request)
    events = body.get("events") if "events" in body else [body]
    if not isinstance(events, list):
        raise HTTPException(status_code=422, detail="events must be a list.")
    _analytics_intake_gate(request, cost=max(1, len(events)))
    store = _get_analytics_store()
    try:
        result = await store.record_events(interaction_id, events)
    except _EventValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except _DupEventConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        return _analytics_storage_unavailable(e)
    from fastapi.responses import JSONResponse
    all_dup = all(r["duplicate"] for r in result["results"])
    return JSONResponse(status_code=200 if all_dup else 202, content=result)


@app.post("/api/analytics/interactions/{interaction_id}/finish")
async def analytics_interaction_finish(interaction_id: str, request: Request):
    """Close an interaction. Conflicting finish → 409 (closed never reopens);
    semantic duplicate (same outcome + answer) → 200. Oversized final_answer
    is REJECTED (422) — the client caps before sending."""
    _analytics_intake_gate(request)
    body = await _analytics_body(request)
    body["interaction_id"] = interaction_id
    store = _get_analytics_store()
    try:
        result = await store.record_finish(body)
    except _EventValidationError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except (_InteractionConflict, _DupEventConflict) as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        return _analytics_storage_unavailable(e)
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=200 if result["duplicate"] else 202,
                        content=result)


# --- Stats read API (docs/STATISTICS_SPEC.md §5/§6) ---------------------------
# All reads are diag-gated (single access level per the locked decision).
# On-demand SQL over analytics.db; ranges are [from, to) UTC, default 28d,
# max 366d. NO client_type filtering anywhere (assume all usage is human).

def _stats_range(from_: Optional[str], to: Optional[str]) -> tuple:
    """Parse/normalize ?from=&to= → (from_iso, to_iso). 422 on invalid."""
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    from api.analytics_store import _parse_ts as _pts
    now = _dt.now(_tz.utc)
    to_dt = _pts(to) if to else now
    if to is not None and to_dt is None:
        raise HTTPException(status_code=422, detail="Invalid `to` timestamp.")
    frm_dt = _pts(from_) if from_ else (to_dt - _td(days=28))
    if from_ is not None and frm_dt is None:
        raise HTTPException(status_code=422, detail="Invalid `from` timestamp.")
    if frm_dt >= to_dt:
        raise HTTPException(status_code=422, detail="`from` must be before `to`.")
    if (to_dt - frm_dt) > _td(days=366):
        raise HTTPException(status_code=422, detail="Range exceeds 366 days.")
    return frm_dt.isoformat(), to_dt.isoformat()


def _auto_bucket(frm: str, to: str) -> str:
    from datetime import datetime as _dt, timedelta as _td
    span = _dt.fromisoformat(to) - _dt.fromisoformat(frm)
    if span <= _td(hours=48):
        return "hour"
    if span <= _td(days=120):
        return "day"
    return "week"


@app.get("/api/stats/headline")
async def stats_headline(request: Request,
                         from_: Optional[str] = Query(None, alias="from"),
                         to: Optional[str] = Query(None)):
    """The 10 headline metrics (semantics: docs/STATISTICS_SPEC.md §5).
    `available_wikis` is a current-state metric from wiki storage enumeration
    (ignores the range) — the other nine come from analytics events."""
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    metrics = await _get_analytics_store().stats_headline(frm, t)
    try:
        available = len(_ws.list_all_wikis())
    except Exception:
        available = 0
    return {"from": frm, "to": t,
            "metrics": {"available_wikis": available, **metrics}}


@app.get("/api/stats/timeseries")
async def stats_timeseries(request: Request,
                           metrics: str = Query("interactions"),
                           from_: Optional[str] = Query(None, alias="from"),
                           to: Optional[str] = Query(None),
                           bucket: Optional[str] = Query(None)):
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    b = bucket or _auto_bucket(frm, t)
    if b not in ("hour", "day", "week"):
        raise HTTPException(status_code=422, detail=f"Unknown bucket: {b}")
    names = [m.strip() for m in metrics.split(",") if m.strip()]
    from api.analytics_store import EventValidationError as _EVE
    try:
        series = await _get_analytics_store().stats_timeseries(names, frm, t, b)
    except _EVE as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"from": frm, "to": t, "bucket": b, "series": series}


@app.get("/api/stats/adoption")
async def stats_adoption(request: Request,
                         from_: Optional[str] = Query(None, alias="from"),
                         to: Optional[str] = Query(None)):
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    return {"from": frm, "to": t,
            **(await _get_analytics_store().stats_adoption(frm, t))}


@app.get("/api/stats/delivery")
async def stats_delivery(request: Request,
                         from_: Optional[str] = Query(None, alias="from"),
                         to: Optional[str] = Query(None)):
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    return {"from": frm, "to": t,
            **(await _get_analytics_store().stats_delivery(frm, t))}


@app.get("/api/stats/quality")
async def stats_quality(request: Request,
                        from_: Optional[str] = Query(None, alias="from"),
                        to: Optional[str] = Query(None)):
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    return {"from": frm, "to": t,
            **(await _get_analytics_store().stats_quality(frm, t))}


@app.get("/api/stats/operations")
async def stats_operations(request: Request,
                           from_: Optional[str] = Query(None, alias="from"),
                           to: Optional[str] = Query(None)):
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    return {"from": frm, "to": t,
            **(await _get_analytics_store().stats_operations(frm, t))}


@app.get("/api/stats/interactions")
async def stats_interactions(request: Request,
                             from_: Optional[str] = Query(None, alias="from"),
                             to: Optional[str] = Query(None),
                             status: Optional[str] = Query(None),
                             repo_key: Optional[str] = Query(None),
                             actor_id: Optional[str] = Query(None),
                             installation_id: Optional[str] = Query(None),
                             limit: int = Query(50, ge=1, le=200)):
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    rows = await _get_analytics_store().list_interactions(
        frm, t, status=status, repo_key=repo_key, actor_id=actor_id,
        installation_id=installation_id, limit=limit)
    return {"from": frm, "to": t, "interactions": rows}


@app.get("/api/stats/repos")
async def stats_repos(request: Request,
                      from_: Optional[str] = Query(None, alias="from"),
                      to: Optional[str] = Query(None)):
    """Per-repository usage summary."""
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    return {"from": frm, "to": t,
            "repos": await _get_analytics_store().stats_repos(frm, t)}


@app.get("/api/stats/repos/{repo_key}")
async def stats_repo_detail(repo_key: str, request: Request,
                            from_: Optional[str] = Query(None, alias="from"),
                            to: Optional[str] = Query(None)):
    """One repository's event-type counts + recent operational events."""
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    return {"from": frm, "to": t, "repo_key": repo_key,
            **(await _get_analytics_store().stats_repo_detail(repo_key, frm, t))}


@app.get("/api/stats/interactions/{interaction_id}")
async def stats_interaction_detail(interaction_id: str, request: Request):
    """One interaction's projection + its ordered event chain."""
    _diag_gate(request)
    store = _get_analytics_store()
    it = await store.get_interaction(interaction_id)
    if it is None:
        raise HTTPException(status_code=404, detail="Interaction not found")
    events = await store.get_events(interaction_id)
    return {"interaction": it, "events": events}


@app.get("/api/stats/events")
async def stats_raw_events(request: Request,
                           from_: Optional[str] = Query(None, alias="from"),
                           to: Optional[str] = Query(None),
                           event_type: Optional[str] = Query(None),
                           interaction_id: Optional[str] = Query(None),
                           limit: int = Query(100, ge=1, le=500)):
    """Raw event inspection (diagnostics)."""
    _diag_gate(request)
    frm, t = _stats_range(from_, to)
    rows = await _get_analytics_store().list_raw_events(
        frm, t, event_type=event_type, interaction_id=interaction_id,
        limit=limit)
    return {"from": frm, "to": t, "events": rows}


# --- Home feed (U16, codex round-2 consult) ---------------------------------
# One narrow, UNGATED projection powering the Home page's positive strip and
# "Recent questions" — the /api/stats/* diag-token gates stay untouched.
# POSITIVE events only, SAFE FIELDS ONLY: kind, repo_key, timestamp, count.
# Never analytics detail, actor/install/machine identity, raw question
# variants, job parameters, errors, or paths.

_HOME_FEED_KINDS = {
    "stale_update.completed": "context_refreshed",
    "generation.completed": "context_generated",
    "commits.incorporated": "commits_incorporated",
    "conflict.resolved": "conflict_resolved",
    "skill.package_downloaded": "skill_downloaded",
}


@app.get("/api/home/feed")
async def home_feed():
    """Positive-only Home feed: recent good news (30d window) + recently
    asked served questions. Every section fails open to empty — Home must
    render even when analytics/FAQ stores are absent (fresh deploy)."""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    frm = (now - timedelta(days=30)).isoformat()
    to = now.isoformat()

    news: list = []
    try:
        rows = await _get_analytics_store().list_raw_events(frm, to, limit=200)
        for r in rows:
            kind = _HOME_FEED_KINDS.get(r.get("event_type") or "")
            if not kind:
                continue
            news.append({
                "kind": kind,
                "repo_key": r.get("repo_key"),
                "at": r.get("occurred_at"),
                "count": r.get("count_value"),
            })
            if len(news) >= 50:
                break
    except Exception:  # noqa: BLE001 — fail-open per section
        news = []

    questions: list = []
    try:
        from api.faq_store import FAQStore, faq_db_exists
        if faq_db_exists():
            for q in await FAQStore().list_served_recent(5):
                questions.append({
                    "repo_key": q["repo_key"],
                    "question": q["canonical"],
                    "last_asked_at": q["last_seen"],
                    "page_id": q["slug"],
                })
    except Exception:  # noqa: BLE001 — fail-open per section
        questions = []

    return {"as_of": to, "window_days": 30,
            "news": news, "recent_questions": questions}


# --- Auto Correction toggle (the global CONFLICT_RECONCILE schedule) --------
# The toggle IS the sentinel schedule's `enabled` flag (single source of truth).
# Exposed via dedicated endpoints because the generic schedule API is 5-part
# fail-closed and would reject the sentinel key.

from api.job_model import JobType as _JobType
from api.job_store import (
    SENTINEL_CONFLICT_REPO_KEY as _AC_SENTINEL,
    DEFAULT_CONFLICT_CRON as _AC_CRON,
)


async def _find_auto_correction_schedule(store):
    for s in await store.list_schedules():
        if s.job_type == _JobType.CONFLICT_RECONCILE and s.repo_key == _AC_SENTINEL:
            return s
    return None


@app.get("/api/settings/auto-correction")
async def get_auto_correction():
    """Read the global Auto Correction toggle (sentinel schedule's enabled)."""
    store = _get_store()
    s = await _find_auto_correction_schedule(store)
    return {
        "enabled": bool(s.enabled) if s else False,
        "schedule_id": s.id if s else None,
        "cron": s.cron if s else _AC_CRON,
        "description": (
            "Automatically review and fix reported wiki/source conflicts "
            "each night."
        ),
    }


class _AutoCorrectionBody(BaseModel):
    enabled: bool


@app.put("/api/settings/auto-correction")
async def set_auto_correction(body: _AutoCorrectionBody, request: Request = None):
    """Toggle global Auto Correction. Off = disable (never delete) the schedule."""
    store = _get_store()
    s = await _find_auto_correction_schedule(store)
    if s is None:
        s = await store.ensure_schedule_exists(
            job_type=_JobType.CONFLICT_RECONCILE, repo_key=_AC_SENTINEL,
            cron=_AC_CRON, enabled=body.enabled,
        )
    await store.update_schedule(s.id, enabled=body.enabled)
    await audit.record(store, action=audit.A.AUTO_CORRECTION_TOGGLE,
                       request=request, target=str(s.id),
                       detail={"enabled": body.enabled})
    return {"enabled": body.enabled, "schedule_id": s.id}


# ---------------------------------------------------------------------------
# FAQ (docs/FAQ_DESIGN.md §10): settings toggle (= sentinel schedule.enabled,
# the auto-correction pattern), a sentinel-compatible run-now (the generic
# trigger endpoint requires a 5-part key — codex A2), and the read/pin surface
# for the UI. Artifact serving needs nothing here: FAQ pages ride the normal
# lookup/zip/skill paths.
# ---------------------------------------------------------------------------

async def _find_faq_schedule(store):
    from api.job_model import JobType as _JT
    for sch in await store.list_schedules():
        if sch.job_type == _JT.FAQ_MAINTENANCE and sch.repo_key == _AC_SENTINEL:
            return sch
    return None


@app.get("/api/settings/faq")
async def get_faq_settings():
    from api.job_store import DEFAULT_FAQ_CRON
    store = _get_store()
    s2 = await _find_faq_schedule(store)
    return {
        "enabled": bool(s2.enabled) if s2 else False,
        "schedule_id": s2.id if s2 else None,
        "cron": s2.cron if s2 else DEFAULT_FAQ_CRON,
        "description": ("Nightly FAQ maintenance: cluster asked questions, "
                        "publish source-verified FAQ pages, refresh rankings."),
    }


class _FaqToggleBody(BaseModel):
    enabled: bool


@app.put("/api/settings/faq")
async def set_faq_settings(body: _FaqToggleBody, request: Request = None):
    from api.job_model import JobType as _JT
    from api.job_store import DEFAULT_FAQ_CRON
    store = _get_store()
    s2 = await _find_faq_schedule(store)
    if s2 is None:
        s2 = await store.ensure_schedule_exists(
            job_type=_JT.FAQ_MAINTENANCE, repo_key=_AC_SENTINEL,
            cron=DEFAULT_FAQ_CRON, enabled=body.enabled)
    await store.update_schedule(s2.id, enabled=body.enabled)
    await audit.record(store, action=audit.A.FAQ_TOGGLE, request=request,
                       target=str(s2.id), detail={"enabled": body.enabled})
    return {"enabled": body.enabled, "schedule_id": s2.id}


@app.post("/api/settings/faq/run-now")
async def faq_run_now(request: Request = None):
    """Sentinel-compatible manual trigger (codex A2: the generic
    /api/jobs/trigger endpoint rejects the repo-less sentinel key)."""
    import api.jobs.faq_maintenance  # noqa: F401  register handler
    from api.job_model import (IdempotencyConflict, JobType as _JT,
                               Priority as _Prio, TriggerType as _Trig)
    store = _get_store()
    provider = os.environ.get("PRELUDE_DEFAULT_PROVIDER",
                              "claude-code-subscription")
    try:
        job = await store.create_job(
            job_type=_JT.FAQ_MAINTENANCE, repo_key=_AC_SENTINEL,
            trigger=_Trig.MANUAL, priority=_Prio.HIGH, provider=provider,
            params={})
    except IdempotencyConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    attached = bool(getattr(job, "attached_existing", False))
    await audit.record(store, action=audit.A.FAQ_RUN_NOW, request=request,
                       target=job.job_id, detail={"attached": attached})
    return {"job_id": job.job_id, "status": job.status,
            "attached_existing": attached}


def _cluster_public(row) -> dict:
    import json as _j
    return {
        "cluster_id": row["id"], "slug": row["slug"],
        "canonical": row["canonical"], "status": row["status"],
        "pinned": bool(row["pinned"]),
        "freshness": round(row["freshness"], 2),
        "uniq_sessions_100d": row["uniq_sessions_100d"],
        "rank_7d": row["rank_7d"], "rank_30d": row["rank_30d"],
        "rank_100d": row["rank_100d"],
        "score_7d": row["score_7d"], "score_30d": row["score_30d"],
        "score_100d": row["score_100d"],
        "answer_source": row["answer_source"],
        "cited_files": _j.loads(row["cited_files"] or "[]"),
        "regen_reasons": _j.loads(row["regen_reasons"] or "[]"),
        "page_written_at": row["page_written_at"],
        "last_seen": row["last_seen"],
        "page_id": f"prelude-faq__{row['slug']}"
                   if row["status"] == "served" else None,
    }


@app.get("/api/faq/{key}/rankings")
async def faq_rankings(key: str):
    from api.faq_store import FAQStore, FaqConfig, faq_db_exists
    if not faq_db_exists():
        return {"windows": {}, "repo_key": key}
    fstore = FAQStore()
    rows = await fstore.list_clusters(key)
    # Per-repo policy applies to the LIVE API exactly as to rendered artifacts
    # (HR #6: include_latent opt-out + ignored_patterns are privacy controls).
    from api.faq_config import load_faq_config
    from api.faq_intake import _matches_ignored
    from api.job_model import parse_repo_key as _prk2
    try:
        _rt, _ow, _rp, _lg = _prk2(key)
        cfg = load_faq_config(_rt, _ow, _rp)
    except Exception:  # noqa: BLE001 — unparseable key → defaults
        cfg = FaqConfig()
    visible = [r for r in rows
               if not _matches_ignored(r["canonical"], cfg.ignored_patterns)]
    served = [r for r in visible if r["status"] == "served"]
    latent = [r for r in visible if r["status"] == "latent"] \
        if cfg.ranking_include_latent else []
    windows = {}
    for wk, col in (("7d", "score_7d"), ("30d", "score_30d"),
                    ("100d", "score_100d")):
        limit = cfg.ranking_windows[wk]["limit"]
        # Boards rank PUBLISHED answers only (user amendment: unclickable
        # rows are useless to readers); latent demand goes to `unanswered`.
        ranked = sorted((r for r in served if (r[col] or 0) > 0),
                        key=lambda r: (-(r[col] or 0), r["id"]))[:limit]
        windows[wk] = [_cluster_public(r) for r in ranked]
    unanswered = sorted((r for r in latent if (r["score_7d"] or 0) > 0
                         or (r["score_30d"] or 0) > 0),
                        key=lambda r: (-(r["score_30d"] or 0), r["id"]))[:10]
    return {"repo_key": key, "windows": windows,
            "unanswered": [_cluster_public(r) for r in unanswered]}


class _FaqPinBody(BaseModel):
    cluster_id: str
    pinned: bool


@app.post("/api/faq/{key}/pin")
async def faq_pin(key: str, body: _FaqPinBody, request: Request = None):
    from api.faq_store import FAQStore, faq_db_exists
    if not faq_db_exists():
        raise HTTPException(status_code=404, detail="FAQ store absent")
    fstore = FAQStore()
    row = await fstore.get_cluster(body.cluster_id)
    if row is None or row["repo_key"] != key:
        raise HTTPException(status_code=404, detail="unknown cluster for key")
    await fstore.set_pinned(body.cluster_id, body.pinned)
    await audit.record(_get_store(), action=audit.A.FAQ_PIN, request=request,
                       target=body.cluster_id,
                       detail={"pinned": body.pinned, "repo_key": key})
    return {"cluster_id": body.cluster_id, "pinned": body.pinned}


@app.get("/api/faq/{key}")
async def faq_clusters(key: str):
    from api.faq_store import FAQStore, faq_db_exists
    if not faq_db_exists():
        return {"repo_key": key, "clusters": []}
    fstore = FAQStore()
    rows = await fstore.list_clusters(key)
    return {"repo_key": key,
            "clusters": [_cluster_public(r) for r in rows
                         if r["status"] != "archived"]}


_SKILL_TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "skill_template")


@app.get("/api/wiki/pages-zip/{key}")
async def wiki_pages_zip(key: str):
    """Return a ZIP of all wiki pages mirroring the pages/ layout that sync.sh produces.

    Structure in the ZIP:
      pages/index.md
      pages/architecture-overview.md
      pages/<module>/page-1.md  ...
    """
    repo_type, owner, repo, language, branch = _parse_wiki_key_branch(key)
    subfolder = _ws.subfolder_for_key(key)  # scoped wikis: zip the right dir
    storage_dir = _ws.get_storage_dir(owner, repo, repo_type, language,
                                      branch, subfolder)

    buf = io.BytesIO()
    added = 0
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # Repo-level pages (flat under pages/)
        repo_pages_dir = os.path.join(storage_dir, "pages")
        if os.path.isdir(repo_pages_dir):
            for fn in sorted(os.listdir(repo_pages_dir)):
                if fn.endswith(".md"):
                    fp = os.path.join(repo_pages_dir, fn)
                    zf.write(fp, arcname=f"pages/{fn}")
                    added += 1

        # Module pages (pages/<module>/<stem>.md)
        modules_dir = os.path.join(storage_dir, "modules")
        if os.path.isdir(modules_dir):
            for mod in sorted(os.listdir(modules_dir)):
                mod_pages_dir = os.path.join(modules_dir, mod, "pages")
                if not os.path.isdir(mod_pages_dir):
                    continue
                for fn in sorted(os.listdir(mod_pages_dir)):
                    if fn.endswith(".md"):
                        fp = os.path.join(mod_pages_dir, fn)
                        zf.write(fp, arcname=f"pages/{mod}/{fn}")
                        added += 1

    if added == 0:
        raise HTTPException(status_code=404, detail=f"No pages found for key: {key}")

    buf.seek(0)
    filename = f"{repo}-wiki-pages.zip"
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# config.env is SOURCED by bash on the agent's machine — a server_url like
# `http://h; rm -rf ~` would execute on every skill command. Whitelist, don't
# escape: plain http(s), host/port/path characters only, no shell metachars,
# no whitespace, no query/fragment (codex generic-skill review, finding 3).
_SKILL_SERVER_URL_RE = re.compile(r"^https?://[A-Za-z0-9._~%\-:/\[\]]+$")


def _validate_skill_server_url(server_url: str) -> str:
    server_url = server_url.strip().rstrip("/")
    if len(server_url) > 500 or not _SKILL_SERVER_URL_RE.match(server_url):
        raise HTTPException(
            status_code=400,
            detail="server_url must be a plain http(s) base URL "
                   "(no spaces, quotes, or shell metacharacters)",
        )
    return server_url


def _skill_config_fill(value: str) -> str:
    """Escape a value for the single-quoted assignments in config.env.

    config.env is SOURCED by bash on the agent's machine; branch/subfolder
    names are user-controlled at onboarding and may contain shell
    metacharacters. Single-quoting in the template plus this escape keeps
    them pure data; control characters are refused outright (they could
    break the line-oriented format or smuggle new lines past the quoting).
    """
    value = value or ""
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in value):
        raise HTTPException(
            status_code=400,
            detail="control characters are not allowed in skill package fields",
        )
    return value.replace("'", "'\\''")


@app.get("/api/wiki/skill-package/{key}")
async def wiki_skill_package(
    key: str,
    request: Request,
    server_url: str = Query(..., description="Base URL agents will use to reach this server"),
):
    """Return a pre-configured skill ZIP for the given wiki key.

    The ZIP contains SKILL.md, config.env (pre-filled), and
    scripts/prelude.sh (executable) — the skill v2 unified script.
    server_url should be the origin confirmed by the user in the download modal
    (pre-filled from window.location.origin on the frontend).
    """
    repo_type, owner, repo, language, branch = _parse_wiki_key_branch(key)

    # Parse remaining fields from the 5-part key segments
    from api.job_model import _try_split_5part
    p5 = _try_split_5part(key)
    if p5 is None:
        raise HTTPException(status_code=400, detail="skill-package requires a 5-part branch-aware key")
    rt, ow, rp, _bid, lg = p5

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    server_url = _validate_skill_server_url(server_url)

    # Render config.env from template
    config_template_path = os.path.join(_SKILL_TEMPLATE_DIR, "config.env")
    try:
        with open(config_template_path, encoding="utf-8") as f:
            config_content = f.read()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"skill template missing: {e}")

    # Recover the subfolder from the key so the downloaded skill is
    # self-describing: sync.sh passes it to the resolve endpoint if the baked
    # PRELUDE_DEFAULT_KEY ever needs re-resolving. Empty for a whole-repo wiki.
    subfolder = _ws.subfolder_for_key(key)
    config_rendered = (
        config_content
        .replace("{{SERVER_URL}}", _skill_config_fill(server_url))
        .replace("{{KEY}}", _skill_config_fill(key))
        .replace("{{REPO}}", _skill_config_fill(rp))
        .replace("{{BRANCH}}", _skill_config_fill(branch or ""))
        .replace("{{SUBFOLDER}}", _skill_config_fill(subfolder))
        .replace("{{OWNER}}", _skill_config_fill(ow))
        .replace("{{REPO_TYPE}}", _skill_config_fill(rt))
        .replace("{{LANGUAGE}}", _skill_config_fill(lg))
        .replace("{{TIMESTAMP}}", timestamp)
    )

    # Read verbatim files
    # Skill v2: ONE unified script (prelude.sh) replaces sync.sh +
    # report-conflict.sh — a single stable executable = a single permission
    # grant on the agent platform. No legacy compat (locked decision).
    skill_md_path = os.path.join(_SKILL_TEMPLATE_DIR, "SKILL.md")
    prelude_sh_path = os.path.join(_SKILL_TEMPLATE_DIR, "scripts", "prelude.sh")
    gitignore_path = os.path.join(_SKILL_TEMPLATE_DIR, ".gitignore")
    try:
        with open(skill_md_path, encoding="utf-8") as f:
            skill_md_content = f.read()
        with open(prelude_sh_path, encoding="utf-8") as f:
            prelude_sh_content = f.read()
        with open(gitignore_path, encoding="utf-8") as f:
            gitignore_content = f.read()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"skill template missing: {e}")

    # Build ZIP in memory
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("prelude/SKILL.md", skill_md_content)
        zf.writestr("prelude/config.env", config_rendered)
        # Runtime artifacts (.prelude-state/, pages/) must never leak into
        # the HOST repo's git history when the skill dir is committed.
        zf.writestr("prelude/.gitignore", gitignore_content)
        info = zipfile.ZipInfo("prelude/scripts/prelude.sh")
        info.external_attr = 0o755 << 16  # executable bit
        zf.writestr(info, prelude_sh_content)
    buf.seek(0)

    # Server-observed download fact. NO actor attribution — the server cannot
    # know which installation the ZIP will become (spec: never claim an actor
    # unless one was actually supplied).
    from api import analytics as _an
    await _an.record(event_type=_an.E.PACKAGE_DOWNLOADED, request=request,
                     repo_key=key, outcome="ok",
                     bytes_value=buf.getbuffer().nbytes)

    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=prelude-skill-bound.zip"},
    )


@app.get("/api/wiki/skill-package-generic")
async def wiki_skill_package_generic(
    request: Request,
    server_url: str = Query(..., description="Base URL agents will use to reach this server"),
):
    """Repo-UNBOUND skill ZIP (generic skill).

    Same SKILL.md + prelude.sh as the repo-level package (single shared
    template — user DRY decision); config.env carries ONLY the server URL.
    All repo-identity fields stay empty, which SKILL.md Step 0 detects and
    resolves at runtime: the agent pulls the catalog (`prelude.sh list`)
    and matches git remote + branch + working-path LOCALLY (never sends
    local context to the server), asking the user on any ambiguity.
    """
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    server_url = _validate_skill_server_url(server_url)

    config_template_path = os.path.join(_SKILL_TEMPLATE_DIR, "config.env")
    skill_md_path = os.path.join(_SKILL_TEMPLATE_DIR, "SKILL.md")
    prelude_sh_path = os.path.join(_SKILL_TEMPLATE_DIR, "scripts", "prelude.sh")
    gitignore_path = os.path.join(_SKILL_TEMPLATE_DIR, ".gitignore")
    try:
        with open(config_template_path, encoding="utf-8") as f:
            config_content = f.read()
        with open(skill_md_path, encoding="utf-8") as f:
            skill_md_content = f.read()
        with open(prelude_sh_path, encoding="utf-8") as f:
            prelude_sh_content = f.read()
        with open(gitignore_path, encoding="utf-8") as f:
            gitignore_content = f.read()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"skill template missing: {e}")

    config_rendered = (
        config_content
        .replace("{{SERVER_URL}}", _skill_config_fill(server_url))
        .replace("{{KEY}}", "")
        .replace("{{REPO}}", "")
        .replace("{{BRANCH}}", "")
        .replace("{{SUBFOLDER}}", "")
        .replace("{{OWNER}}", "")
        .replace("{{REPO_TYPE}}", "")
        .replace("{{LANGUAGE}}", "")
        .replace("{{TIMESTAMP}}", timestamp)
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("prelude/SKILL.md", skill_md_content)
        zf.writestr("prelude/config.env", config_rendered)
        # Runtime artifacts (.prelude-state/, pages/) must never leak into
        # the HOST repo's git history when the skill dir is committed.
        zf.writestr("prelude/.gitignore", gitignore_content)
        info = zipfile.ZipInfo("prelude/scripts/prelude.sh")
        info.external_attr = 0o755 << 16
        zf.writestr(info, prelude_sh_content)
    buf.seek(0)

    from api import analytics as _an
    await _an.record(event_type=_an.E.PACKAGE_DOWNLOADED, request=request,
                     repo_key=None, outcome="ok",
                     detail={"flavor": "generic"},
                     bytes_value=buf.getbuffer().nbytes)

    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=prelude-skill.zip"},
    )


# --- Wiki Cache Helper Functions ---

from api import wiki_storage


def _wikicache_dir() -> str:
    import api.wiki_storage as _wiki_storage

    cache_dir = os.path.join(_wiki_storage.get_prelude_root(), "wikicache")
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


async def read_wiki_cache(owner: str, repo: str, repo_type: str, language: str,
                           branch: Optional[str] = None,
                           subfolder: str = "") -> Optional[WikiCacheData]:
    """Read wiki cache from the (branch-aware when `branch` given) file
    storage. Migration-only project: there is no legacy single-JSON
    fallback — pre-multi-module caches were rewritten by the Phase 5
    storage migration at startup.

    `subfolder` (default '') scopes the identity dir — an omitted/empty
    subfolder resolves the plain branch dir (byte-identical to today).
    """
    data = wiki_storage.read_full_wiki(owner, repo, repo_type, language, branch, subfolder)
    if not data:
        return None
    try:
        return WikiCacheData(**data)
    except Exception as e:
        logger.error(f"Error parsing wiki cache from storage: {e}")
        return None


async def save_wiki_cache(data: WikiCacheRequest) -> bool:
    """Save wiki cache using multi-module storage layout.

    Phase 3/4: when `data.branch` is set, writes land in the branch-aware
    5-part storage dir so different branches of the same repo never
    overwrite each other.
    """
    import json as _json
    try:
        owner = data.repo.owner
        repo = data.repo.repo
        repo_type = data.repo.type
        lang = data.language
        branch = (data.branch or "").strip() or None
        # Subfolder scope: NORMALIZE (not just strip) so whole-repo aliases
        # ("", ".", "/") collapse to "" and are never recorded as a literal
        # init.subfolder="." (which would misclassify the project listing).
        # Matches P3's write-path treatment. The POST endpoint validates first,
        # so an unsafe value 400s there rather than 500ing here.
        from api.job_model import normalize_subfolder as _norm_sub
        sub = _norm_sub(data.subfolder or "")

        storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, lang, branch, sub)
        init_block: Dict[str, Any] = {
            "owner": owner, "repo": repo,
            "repo_type": repo_type, "language": lang,
        }
        if branch:
            init_block["branch"] = branch
        if sub:
            init_block["subfolder"] = sub
        wiki_storage.update_generation_yaml_safe(
            storage_dir,
            updates={"init": init_block},
        )

        # Use repo name as the module name (single synthetic-root convention).
        # A repo named like a reserved synthetic module (e.g. "prelude-faq")
        # must not collide with that subsystem's directory (FAQ_DESIGN §3.5).
        _mod_name = repo
        if _mod_name.lower() in wiki_storage.RESERVED_SYNTHETIC_MODULES:
            _mod_name = f"{repo}-src"
            logger.warning(f"legacy save: repo name {repo!r} is reserved — "
                           f"writing module dir {_mod_name!r} instead")
        mod_dir = os.path.join(storage_dir, "modules", _mod_name)
        os.makedirs(os.path.join(mod_dir, "pages"), exist_ok=True)

        struct = data.wiki_structure.model_dump()
        with open(os.path.join(mod_dir, "manifest.json"), "w", encoding="utf-8") as _f:
            _json.dump({"wiki_structure": struct}, _f)

        for page_id, page in data.generated_pages.items():
            content = page.content if hasattr(page, 'content') else page.get('content', '')
            if content:
                page_path = os.path.join(mod_dir, "pages", f"{page_id}.md")
                with open(page_path, "w", encoding="utf-8") as _f:
                    _f.write(content)

        logger.info(f"Saved wiki: {owner}/{repo} ({len(data.generated_pages)} pages)")
        return True
    except Exception as e:
        logger.error(f"Failed to save wiki: {e}", exc_info=True)
        return False

# --- Wiki Cache API Endpoints ---

@app.get("/api/wiki/bootstrap")
async def get_wiki_bootstrap(
    owner: str = Query(...),
    repo: str = Query(...),
    repo_type: str = Query(...),
    language: str = Query(...),
    branch: str = Query(..., description="Canonical branch (required, like /api/wiki_cache)"),
    subfolder: str = Query("", description="Subfolder scope; empty = whole repo"),
    page: str = Query("", description="Initial page id to inline (else the first page)"),
):
    """U14e structure-first bootstrap (docs/PERF_BOOTSTRAP_PLAN.md): the wiki's
    NAVIGATION model + git/guidance/filters + revision + completeness + ONE
    initial page's content — everything the repo page needs for first paint,
    WITHOUT the other pages' bodies. Page bodies load lazily via
    GET /api/wiki/lookup/page/{key}/{page_id}."""
    branch_norm = (branch or "").strip()
    if not branch_norm:
        raise HTTPException(status_code=400, detail="branch is required")
    from api.job_model import normalize_subfolder
    try:
        _sub = normalize_subfolder(subfolder)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    from api.wiki_storage import read_wiki_bootstrap
    data = await asyncio.to_thread(
        read_wiki_bootstrap, owner, repo, repo_type, language, branch_norm,
        _sub, (page or "").strip() or None,
    )
    if data is not None:
        # Contract field (perf consult step 2): lets the client skip the
        # duplicate canonical resolve and key its page-lookup calls.
        from api.job_model import make_repo_key
        data["repo_key"] = make_repo_key(
            repo_type, owner, repo, language, branch_norm, _sub)
    return data  # null when no wiki exists (same contract as wiki_cache)


@app.get("/api/wiki_cache", response_model=Optional[WikiCacheData])
async def get_cached_wiki(
    owner: str = Query(..., description="Repository owner"),
    repo: str = Query(..., description="Repository name"),
    repo_type: str = Query(..., description="Repository type (e.g., github, gitlab)"),
    language: str = Query(..., description="Language of the wiki content"),
    branch: str = Query(
        ...,
        description=(
            "Branch identity (Phase 4 E, REQUIRED). The cache lookup is "
            "branch-aware — main vs 7.6 wikis of the same repo are separate. "
            "Omitting this is a 400; no legacy 4-part path remains."
        ),
    ),
    subfolder: str = Query(
        "",
        description=(
            "Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). Empty ⇒ whole "
            "repo (byte-identical to today). A non-empty value reads the "
            "subfolder-scoped wiki; whole-repo and subfolder wikis of the "
            "same repo+branch are distinct. Unsafe paths (.. / absolute) → 400."
        ),
    ),
):
    """Retrieves cached wiki data (structure + generated pages) for a
    (repo, branch, subfolder) identity. Phase 4 E: branch is required — no
    legacy 4-part cache lookup exists. P4: subfolder (default '') scopes the
    identity; whole-repo and subfolder wikis coexist as distinct entries.
    """
    branch_norm = (branch or "").strip()
    if not branch_norm:
        raise HTTPException(
            status_code=400,
            detail=(
                "branch is required (no legacy 4-part lookup). "
                "Use /api/branch/canonical to resolve the canonical branch first."
            ),
        )
    from api.job_model import normalize_subfolder
    try:
        _sub = normalize_subfolder(subfolder)  # raises on unsafe; aliases→""
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Language validation
    supported_langs = configs["lang_config"]["supported_languages"]
    if not supported_langs.__contains__(language):
        language = configs["lang_config"]["default"]

    logger.info(f"Attempting to retrieve wiki cache for {owner}/{repo} ({repo_type}), branch={branch_norm}, subfolder={_sub!r}, lang: {language}")
    cached_data = await read_wiki_cache(owner, repo, repo_type, language, branch_norm, _sub)
    if cached_data:
        return cached_data
    else:
        # Return 200 with null body if not found, as frontend expects this behavior
        logger.info(f"Wiki cache not found for {owner}/{repo} ({repo_type}), branch={branch_norm}, lang: {language}")
        return None

@app.post("/api/wiki_cache")
async def store_wiki_cache(request_data: WikiCacheRequest):
    """
    Stores generated wiki data (structure and pages) to the server-side cache.
    """
    # Branch-as-identity (Phase 4 E): a wiki cache write MUST target a
    # specific branch. Reject a missing/empty branch with 400 rather than
    # letting make_repo_key raise a generic 500 — mirrors GET/DELETE
    # /api/wiki_cache, which also require `branch`.
    if not (request_data.branch or "").strip():
        raise HTTPException(
            status_code=400,
            detail="branch is required (branch-as-identity); no branchless wiki cache writes",
        )

    # Validate the subfolder scope → 400 on an unsafe value (so save_wiki_cache's
    # broad except doesn't turn it into a 500).
    from api.job_model import normalize_subfolder
    try:
        normalize_subfolder(request_data.subfolder)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Language validation
    supported_langs = configs["lang_config"]["supported_languages"]

    if not supported_langs.__contains__(request_data.language):
        request_data.language = configs["lang_config"]["default"]

    logger.info(f"Attempting to save wiki cache for {request_data.repo.owner}/{request_data.repo.repo} ({request_data.repo.type}), lang: {request_data.language}")
    success = await save_wiki_cache(request_data)
    if success:
        return {"message": "Wiki cache saved successfully"}
    else:
        raise HTTPException(status_code=500, detail="Failed to save wiki cache")


class WikiFiltersRequest(BaseModel):
    owner: str
    repo: str
    repo_type: str
    language: str
    repo_url: Optional[str] = None
    local_path: Optional[str] = None
    branch: Optional[str] = None
    # Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). Empty/None ⇒ whole-repo
    # filters dir (byte-identical to today); a non-empty value scopes filters
    # to the subfolder wiki so whole-repo and subfolder filters don't share.
    subfolder: Optional[str] = None
    token: Optional[str] = None
    excluded_dirs: Optional[str] = None
    excluded_files: Optional[str] = None
    included_dirs: Optional[str] = None
    included_files: Optional[str] = None


@app.post("/api/wiki/filters")
async def save_wiki_filters(request: WikiFiltersRequest, http_request: Request = None):
    """Persist file filters to generation.yaml immediately on Generate click.

    Called before job creation so filters survive a page refresh during a
    long-running generation.  generation.yaml is the authoritative store;
    manifest.json is output metadata updated only at job completion.
    """
    # Phase 3: resolve the canonical branch so filters land in the 5-part
    # branch-keyed dir (the same dir generation later reads them from).
    from api.branch_resolve import resolve_canonical_branch, BranchResolutionError
    from api.job_model import normalize_subfolder
    # P4: subfolder (default '') scopes filters to the subfolder wiki so
    # whole-repo and subfolder filters of the same repo+branch don't share.
    try:
        _sub = normalize_subfolder(request.subfolder)  # raises on unsafe ..,/abs
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        canonical_branch = resolve_canonical_branch(
            requested_branch=request.branch,
            repo_type=request.repo_type,
            repo_url=request.repo_url,
            local_path=request.local_path,
            token=request.token,
        )
    except BranchResolutionError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        await asyncio.to_thread(
            wiki_storage.save_file_filters,
            request.owner, request.repo, request.repo_type, request.language,
            {
                "excluded_dirs": request.excluded_dirs or "",
                "excluded_files": request.excluded_files or "",
                "included_dirs": request.included_dirs or "",
                "included_files": request.included_files or "",
            },
            canonical_branch,
            _sub,
        )
        try:
            _filt_key = make_repo_key(request.repo_type, request.owner,
                                      request.repo, request.language,
                                      canonical_branch, _sub)
        except Exception:
            _filt_key = None
        await audit.record(store=_get_store(), action=audit.A.FILTERS_SAVE,
                           request=http_request, repo_key=_filt_key,
                           detail={"branch": canonical_branch,
                                   **({"subfolder": _sub} if _sub else {})})
        return {"ok": True}
    except Exception as e:
        logger.error(f"save_wiki_filters failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/wiki_cache")
async def delete_wiki_cache(
    owner: str = Query(..., description="Repository owner"),
    repo: str = Query(..., description="Repository name"),
    repo_type: str = Query(..., description="Repository type (e.g., github, gitlab)"),
    language: str = Query(..., description="Language of the wiki content"),
    branch: str = Query(
        ...,
        description=(
            "Phase 4 E (REQUIRED) branch identity. Only the wiki/schedule "
            "for (repo, branch) is deleted — other branches coexist untouched. "
            "Omitting this is a 400; no legacy 4-part bare-key delete remains."
        ),
    ),
    subfolder: str = Query(
        "",
        description=(
            "Subfolder scope (docs/SUBFOLDER_WIKI_DESIGN.md). Empty ⇒ whole "
            "repo (byte-identical to today). A non-empty value deletes ONLY "
            "the subfolder-scoped wiki + ITS schedule; sibling scopes and the "
            "whole-repo wiki are untouched. Unsafe paths (.. / absolute) → 400."
        ),
    ),
    authorization_code: Optional[str] = Query(None, description="Authorization code"),
    request: Request = None,
):
    """Deletes the wiki cache + STALE_UPDATE schedule for a SPECIFIC
    (repo, branch, subfolder) identity. Phase 4 E: branch is required.
    P4: subfolder (default '') scopes the delete — deleting a scoped wiki
    leaves the whole-repo wiki and sibling scopes intact.
    """
    branch_norm = (branch or "").strip()
    if not branch_norm:
        raise HTTPException(
            status_code=400,
            detail=(
                "branch is required (no legacy 4-part delete). "
                "Use /api/branch/canonical to resolve the canonical branch first."
            ),
        )
    from api.job_model import normalize_subfolder
    try:
        _sub = normalize_subfolder(subfolder)  # raises on unsafe ..,/abs; aliases→""
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # Language validation
    supported_langs = configs["lang_config"]["supported_languages"]
    if not supported_langs.__contains__(language):
        raise HTTPException(status_code=400, detail="Language is not supported")

    if WIKI_AUTH_MODE:
        logger.info("check the authorization code")
        if not authorization_code or WIKI_AUTH_CODE != authorization_code:
            raise HTTPException(status_code=401, detail="Authorization code is invalid")

    logger.info(
        f"Attempting to delete wiki cache for {owner}/{repo} ({repo_type}), "
        f"branch={branch_norm}, subfolder={_sub!r}, lang: {language}"
    )

    # Delete file-based storage (branch+scope-aware). Migration-only project:
    # the legacy single-JSON cache fallback was stripped in Phase 4.
    # Capture this wiki's clone_root BEFORE the dir (and its
    # generation.yaml) is removed — the cascade's refcounted clone delete
    # needs it (P1 delete-cascade v2).
    _clone_root = None
    try:
        import yaml as _yaml
        _gen_p = os.path.join(
            wiki_storage.get_storage_dir(owner, repo, repo_type, language,
                                         branch_norm, _sub),
            "generation.yaml")
        if os.path.isfile(_gen_p):
            with open(_gen_p, encoding="utf-8") as _f:
                _init = (_yaml.safe_load(_f) or {}).get("init", {}) or {}
            _clone_root = _init.get("clone_root") or _init.get("repo_path")
    except Exception as _e:
        logger.warning(f"cascade: could not read clone_root pre-delete: {_e}")
    deleted = wiki_storage.delete_wiki(owner, repo, repo_type, language, branch_norm, _sub)

    # Delete any associated STALE_UPDATE schedule so the auto-update
    # job does not fire for a wiki that no longer exists. Subfolder is
    # folded into the key so deleting a scoped wiki removes ITS schedule,
    # not the whole-repo one.
    from api.job_model import make_repo_key, JobType
    repo_key = make_repo_key(repo_type, owner, repo, language, branch_norm, _sub)
    store = _get_store()
    # ---- Delete cascade v2 (P1): everything this identity owns. Every
    # step is best-effort AND individually reported — a partial failure
    # must be visible in the response, never a silent success (codex,
    # incl. the schedule step: previously log-only).
    cascade: dict[str, str] = {}
    try:
        schedules = await store.list_schedules()
        _n_sched = 0
        for sched in schedules:
            if sched.repo_key == repo_key and sched.job_type == JobType.STALE_UPDATE:
                await store.delete_schedule(sched.id)
                _n_sched += 1
                logger.info(f"Deleted STALE_UPDATE schedule {sched.id} for {repo_key}")
        cascade["schedule"] = f"ok {_n_sched}"
    except Exception as e:
        cascade["schedule"] = f"error: {e}"
        logger.warning(f"Failed to clean up schedule for {repo_key}: {e}")
    if deleted:
        # FAQ state (clusters cascade variants+signals; ledger; tombstones).
        try:
            from api.faq_store import FAQStore, faq_db_exists
            if faq_db_exists():
                _fs = await asyncio.to_thread(FAQStore)
                _n = await _fs.purge_repo(repo_key)
                cascade["faq"] = f"ok {_n}"
            else:
                cascade["faq"] = "ok (no faq.db)"
        except Exception as e:
            cascade["faq"] = f"error: {e}"
        # Analytics telemetry for this identity.
        try:
            _n = await _get_analytics_store().purge_repo(repo_key)
            cascade["analytics"] = f"ok {_n}"
        except Exception as e:
            cascade["analytics"] = f"error: {e}"
        # Stored git token.
        try:
            removed = await store.delete_secret(repo_key, "token")
            cascade["token"] = "ok removed" if removed else "ok (none stored)"
        except Exception as e:
            cascade["token"] = f"error: {e}"
        # Conflicts (open AND terminal — their pages no longer exist).
        try:
            _n = await store.delete_conflicts_for_repo(repo_key)
            cascade["conflicts"] = f"ok {_n}"
        except Exception as e:
            cascade["conflicts"] = f"error: {e}"
        # Survivor set drives the two refcounted deletions below.
        try:
            survivors = await asyncio.to_thread(wiki_storage.list_all_wikis)
        except Exception as e:
            survivors = None
            cascade["survivor_scan"] = f"error: {e}"
        # faq_config yaml is keyed (type, owner, repo) — shared across
        # branches/scopes; delete only with the LAST wiki of the repo.
        try:
            if survivors is not None:
                same_repo = [w for w in survivors
                             if (w.get("repo_type"), w.get("owner"),
                                 w.get("repo")) == (repo_type, owner, repo)]
                if not same_repo:
                    from api.faq_config import faq_config_path
                    _p = faq_config_path(repo_type, owner, repo)
                    if os.path.isfile(_p):
                        os.remove(_p)
                        cascade["faq_config"] = "ok removed"
                    else:
                        cascade["faq_config"] = "ok (none)"
                else:
                    cascade["faq_config"] = f"kept ({len(same_repo)} sibling wikis)"
        except Exception as e:
            cascade["faq_config"] = f"error: {e}"
        # Clone: reference-counted via surviving generation.yaml files
        # (data-driven — conventions for clone dirs varied over time).
        try:
            if _clone_root and os.path.isdir(_clone_root) and survivors is not None:
                import yaml as _yaml
                still_referenced = False
                for w in survivors:
                    try:
                        # w["key"] is the exact 5-part cache dir name — no
                        # identity re-derivation needed (subfolder is baked
                        # into the branch-id hash). Root via wiki_storage,
                        # Resolve the root at call time so test isolation is
                        # preserved.
                        _gp = os.path.join(wiki_storage.get_prelude_root(),
                                           "wikicache", w["key"],
                                           "generation.yaml")
                        if not os.path.isfile(_gp):
                            continue
                        with open(_gp, encoding="utf-8") as _f:
                            _ini = (_yaml.safe_load(_f) or {}).get("init", {}) or {}
                        _cr = _ini.get("clone_root") or _ini.get("repo_path")
                        if _cr and os.path.realpath(_cr) == os.path.realpath(_clone_root):
                            still_referenced = True
                            break
                    except Exception:
                        continue
                # Safety: only ever delete inside <prelude root>/clones — a
                # local_path onboard points at USER SOURCE, never touch it.
                # Root via wiki_storage so test isolation (patched root)
                # and prod resolve identically.
                clones_root = os.path.realpath(
                    os.path.join(wiki_storage.get_prelude_root(), "clones"))
                inside = os.path.realpath(_clone_root).startswith(
                    clones_root + os.sep)
                if still_referenced:
                    cascade["clone"] = "kept (referenced by sibling wiki)"
                elif not inside:
                    cascade["clone"] = "kept (outside clones/ — user path)"
                else:
                    import shutil as _sh
                    await asyncio.to_thread(_sh.rmtree, _clone_root,
                                            ignore_errors=False)
                    cascade["clone"] = "ok removed"
            elif _clone_root:
                cascade["clone"] = "ok (already absent)" \
                    if not os.path.isdir(_clone_root) else "kept (scan failed)"
        except Exception as e:
            cascade["clone"] = f"error: {e}"
        _errors = {k: v for k, v in cascade.items() if v.startswith("error")}
        if _errors:
            logger.warning(f"wiki delete cascade PARTIAL for {repo_key}: {_errors}")
        await audit.record(store, action=audit.A.WIKI_CACHE_DELETE, request=request,
                           repo_key=repo_key,
                           detail={"branch": branch_norm,
                                   **({"subfolder": _sub} if _sub else {}),
                                   "cascade": cascade})
        return {"message": f"Wiki cache for {owner}/{repo} ({language}) deleted successfully",
                "cascade": cascade,
                "cascade_partial_failure": bool(_errors)}
    else:
        raise HTTPException(status_code=404, detail="Wiki cache not found")

@app.get("/health")
async def health_check():
    """Health check endpoint for Docker and monitoring.

    LIVENESS only — deliberately cheap and independent of job progress, so a
    long (3-5h) generation never makes the container look 'unhealthy' and get
    killed by Docker's HEALTHCHECK. Use /api/diagnostics for job/scheduler state.
    """
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "service": "prelude-api"
    }


# --- Version + diagnostics ---------------------------------------------------
# On the Jenkins-hosted deploy there is no host shell (no docker exec/logs);
# HTTP is the only operational window. /version is open (no secrets); the richer
# /api/diagnostics is token-gated. Neither exposes secrets or raw logs.

_VERSION_CACHE: dict = {}


def _cli_version(cmd):
    """Best-effort `<tool> --version`, memoized. None if the tool is absent."""
    key = cmd[0]
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    import subprocess as _sp
    val = None
    try:
        out = _sp.run(cmd, capture_output=True, text=True, timeout=5)
        text = (out.stdout or out.stderr or "").strip()
        val = text.splitlines()[0] if text else None
    except Exception:
        val = None
    _VERSION_CACHE[key] = val
    return val


def _app_version():
    if "app" in _VERSION_CACHE:
        return _VERSION_CACHE["app"]
    val = "unknown"
    try:
        import tomllib
        p = os.path.join(os.path.dirname(__file__), "pyproject.toml")
        with open(p, "rb") as f:
            val = tomllib.load(f).get("project", {}).get("version", "unknown")
    except Exception:
        pass
    _VERSION_CACHE["app"] = val
    return val


def _version_payload():
    import platform as _pf
    return {
        "app": _app_version(),
        "python": _pf.python_version(),
        "claude_cli": _cli_version(["claude", "--version"]),
        "git": _cli_version(["git", "--version"]),
        "node_env": os.environ.get("NODE_ENV"),
        "tz": os.environ.get("TZ") or str(datetime.now().astimezone().tzinfo),
    }


@app.get("/version")
async def version_info():
    """Open: what is actually running (versions only, no secrets) — answers
    'is the deployed build what I expect?' without host access."""
    return _version_payload()


def _diag_gate(request: Request) -> None:
    """Gate /api/diagnostics with a shared token when configured
    (PRELUDE_DIAG_TOKEN, falling back to PRELUDE_CONFLICT_TOKEN), sent as the
    X-Prelude-Diag-Token header. If no token is configured the endpoint is open
    (dev); on a shared host, set the token."""
    expected = (os.environ.get("PRELUDE_DIAG_TOKEN")
                or os.environ.get("PRELUDE_CONFLICT_TOKEN"))
    if expected and request.headers.get("X-Prelude-Diag-Token") != expected:
        raise HTTPException(status_code=403,
                            detail="Invalid or missing diagnostics token.")


@app.get("/api/diagnostics")
async def diagnostics(request: Request):
    """Token-gated runtime status — the HTTP 'remote shell' for a host with no
    SSH. Versions, tool presence, active jobs (+ safe_to_redeploy for the deploy
    job), Auto Correction schedule state, conflict counts, storage/disk usage.
    No secrets, no raw logs."""
    _diag_gate(request)
    store = _get_store()
    out: dict = {"status": "ok", "timestamp": datetime.now().isoformat()}
    out["versions"] = _version_payload()
    out["claude_cli_present"] = bool(out["versions"].get("claude_cli"))
    out["git_present"] = bool(out["versions"].get("git"))

    # Active jobs + a safe-to-redeploy signal the Jenkins deploy job can poll
    # (don't redeploy mid-generation). RATE_LIMITED jobs resume cleanly next
    # launch, so they don't block a redeploy.
    try:
        from api.job_model import JobStatus as _JS
        running = len(await store.list_jobs(status=_JS.RUNNING, limit=500))
        pending = len(await store.list_jobs(status=_JS.PENDING, limit=500))
        rate_limited = len(await store.list_jobs(status=_JS.RATE_LIMITED, limit=500))
        out["jobs"] = {
            "running": running, "pending": pending, "rate_limited": rate_limited,
            "active_total": running + pending + rate_limited,
        }
        out["safe_to_redeploy"] = (running == 0)
    except Exception as e:
        out["jobs"] = {"error": str(e)}

    # Auto Correction schedule state (enabled / cron / last + next fire)
    try:
        sched = await _find_auto_correction_schedule(store)
        if sched is None:
            out["auto_correction"] = {"enabled": False}
        else:
            ac = {"enabled": True, "cron": sched.cron,
                  "last_fired": sched.last_fired}
            try:
                from croniter import croniter
                base = (datetime.fromisoformat(sched.last_fired)
                        if sched.last_fired else datetime.now().astimezone())
                ac["next_run"] = croniter(sched.cron, base).get_next(datetime).isoformat()
            except Exception:
                pass
            out["auto_correction"] = ac
    except Exception as e:
        out["auto_correction"] = {"error": str(e)}

    try:
        out["conflicts"] = await store.conflict_summary()
    except Exception as e:
        out["conflicts"] = {"error": str(e)}

    # Storage / disk — filesystem free space is the real "will it fill the host"
    # guardrail; per-dir counts are cheap (os.scandir), unlike a full du.
    try:
        import shutil as _sh
        root = get_prelude_default_root_path()
        du = _sh.disk_usage(root) if os.path.isdir(root) else None
        db_path = os.environ.get("PRELUDE_DB_PATH", os.path.join(root, "jobs.db"))

        def _count(d):
            try:
                return sum(1 for _ in os.scandir(d))
            except Exception:
                return None

        def _mb(p):
            return (round(os.path.getsize(p) / 2**20, 2)
                    if p and os.path.isfile(p) else None)

        out["storage"] = {
            "prelude_root": root,
            "disk_total_gb": round(du.total / 2**30, 2) if du else None,
            "disk_free_gb": round(du.free / 2**30, 2) if du else None,
            "jobs_db_mb": _mb(db_path),
            # Six-point P6 (shell-less DevOps deploy): ALL databases, so a
            # growth anomaly is visible remotely.
            "faq_db_mb": _mb(os.path.join(root, "faq.db")),
            "analytics_db_mb": _mb(os.environ.get(
                "PRELUDE_ANALYTICS_DB_PATH",
                os.path.join(root, "analytics.db"))),
            "wiki_count": _count(os.path.join(root, "wikicache")),
            "clone_count": _count(os.path.join(root, "clones")),
        }
    except Exception as e:
        out["storage"] = {"error": str(e)}

    # Build identity (P6): DevOps must be able to answer "which code is
    # running?" without shell access. Baked at image build (PRELUDE_GIT_SHA)
    # or read from a dev checkout's .git.
    try:
        sha = os.environ.get("PRELUDE_GIT_SHA")
        if not sha:
            import subprocess as _sp
            _repo_dir = os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))
            if os.path.isdir(os.path.join(_repo_dir, ".git")):
                sha = _sp.run(["git", "-C", _repo_dir, "rev-parse", "HEAD"],
                              capture_output=True, text=True,
                              timeout=5).stdout.strip() or None
        # Claude token health (token-expiry design; reminder-only — the
        # credential itself lives in Jenkins/env, not in the app).
        try:
            cts = await store.get_claude_token_state()
            if cts:
                cts.pop("fingerprint", None)   # hash prefix still not worth exposing
                out["claude_token"] = cts
        except Exception:  # noqa: BLE001 — diagnostics stays best-effort
            pass
        out["build"] = {"git_sha": sha}
    except Exception as e:
        out["build"] = {"error": str(e)}

    return out

@app.get("/")
async def root():
    """Root endpoint to check if the API is running and list available endpoints dynamically."""
    # Collect routes dynamically from the FastAPI app
    endpoints = {}
    for route in app.routes:
        if hasattr(route, "methods") and hasattr(route, "path"):
            # Skip docs and static routes
            if route.path in ["/openapi.json", "/docs", "/redoc", "/favicon.ico"]:
                continue
            # Group endpoints by first path segment
            path_parts = route.path.strip("/").split("/")
            group = path_parts[0].capitalize() if path_parts[0] else "Root"
            method_list = list(route.methods - {"HEAD", "OPTIONS"})
            for method in method_list:
                endpoints.setdefault(group, []).append(f"{method} {route.path}")

    # Optionally, sort endpoints for readability
    for group in endpoints:
        endpoints[group].sort()

    return {
        "message": "Welcome to Streaming API",
        "version": "1.0.0",
        "endpoints": endpoints
    }

# --- Processed Projects Endpoint --- (New Endpoint)
def _wiki_page_module_counts(storage_dir: str) -> tuple[Optional[int], Optional[int]]:
    """(page_count, module_count) from the on-disk wiki layout.

    Pages live in `<dir>/pages/*.md` (repo-level) and
    `<dir>/modules/<m>/pages/*.md` (per module). `page_count` sums both;
    `module_count` is the number of module subdirs, or None for a
    single-module / whole-repo wiki (the FE shows it only when > 1).
    Best-effort — any fs error yields (None, None) rather than breaking the
    listing.
    """
    def _count_md(d: str) -> int:
        try:
            return sum(
                1 for f in os.listdir(d)
                if f.endswith(".md") and f != "INDEX.md"
                and os.path.isfile(os.path.join(d, f))
            )
        except OSError:
            return 0

    try:
        total = _count_md(os.path.join(storage_dir, "pages"))
        modules_dir = os.path.join(storage_dir, "modules")
        try:
            mods = [
                m for m in os.listdir(modules_dir)
                if os.path.isdir(os.path.join(modules_dir, m))
            ]
        except OSError:
            mods = []
        for m in mods:
            total += _count_md(os.path.join(modules_dir, m, "pages"))
        return total, (len(mods) if len(mods) > 1 else None)
    except Exception:  # noqa: BLE001 — fail-open, never break the listing
        return None, None


@app.get("/api/processed_projects", response_model=List[ProcessedProjectEntry])
async def get_processed_projects():
    """
    Lists all processed projects found in the wiki cache directory.
    Scans the new file-based storage layout (one directory per wiki).
    """
    project_entries: List[ProcessedProjectEntry] = []
    wiki_cache_dir = "wikicache"

    try:
        wiki_cache_dir = _wikicache_dir()
        if not os.path.exists(wiki_cache_dir):
            logger.info(f"Cache directory {wiki_cache_dir} not found. Returning empty list.")
            return []

        wikis = await asyncio.to_thread(wiki_storage.list_all_wikis)

        # Fetch all schedules once; index by repo_key.
        from api.job_model import JobType as _JobType
        _store = _get_store()
        all_schedules = await _store.list_schedules()
        schedule_by_key = {
            s.repo_key: s for s in all_schedules
            if s.job_type == _JobType.STALE_UPDATE
        }

        # Generating badge (2026-07-18): ONE grouped query for the newest
        # GENERATE_WIKI job per repo_key (codex CR-002 — a per-card
        # list_jobs() would be a sequential N+1). Fail-open.
        latest_gen_by_key: Dict[str, Any] = {}
        try:
            latest_gen_by_key = await _store.latest_jobs_by_repo(
                _JobType.GENERATE_WIKI)
        except Exception:  # noqa: BLE001
            pass

        # Token expiry badges (danger zone D9): ONE batched metadata read,
        # indexed by repo_key. Fail-open — a store hiccup must not take
        # down the whole listing.
        secret_meta_by_key: Dict[str, dict] = {}
        try:
            secret_meta_by_key = {
                m["repo_key"]: m for m in await _store.list_secret_meta("token")
            }
        except Exception:  # noqa: BLE001
            pass

        # FAQ store for the per-card published-FAQ count (2026-07-10). One
        # shared instance; skipped entirely when the FAQ db doesn't exist yet
        # (fresh deploy) so the listing never depends on FAQ being set up.
        _faq_store = None
        try:
            from api.faq_store import FAQStore as _FAQStore, faq_db_exists as _faq_db_exists
            if _faq_db_exists():
                _faq_store = _FAQStore()
        except Exception:  # noqa: BLE001 — fail-open
            _faq_store = None

        for wiki in wikis:
            try:
                import yaml as _yaml
                # Phase 4 E: pass the wiki's branch through so branch-aware
                # storage dirs resolve correctly. Without this, 5-part wikis
                # would fall through to the legacy 4-part path and could
                # be silently dropped from the listing.
                wiki_branch = wiki.get("branch") or None
                if not wiki_branch:
                    # 5-part dir whose generation.yaml lacks a recoverable
                    # branch — can't compute a storage dir (make_repo_key
                    # would raise). Skip explicitly with a log rather than
                    # relying on the broad except below to swallow it.
                    logger.warning(
                        f"Skipping wiki {wiki['key']}: no recoverable branch "
                        "in generation.yaml (re-onboard to restore it)"
                    )
                    continue
                # P4 bug fix: resolve the dir straight from the wiki's OWN
                # 5-part key (which has the subfolder hashed into it), not by
                # rebuilding from parts (owner/repo/branch) — the latter drops
                # the subfolder and mis-attributes a scoped wiki to the
                # whole-repo dir. get_storage_dir_by_key is correct for every
                # scope (whole-repo and subfolder).
                storage_dir = wiki_storage.get_storage_dir_by_key(wiki["key"])
                gen_path = os.path.join(storage_dir, "generation.yaml")
                gen: dict = {}
                if os.path.isfile(gen_path):
                    stats = await asyncio.to_thread(os.stat, gen_path)
                    with open(gen_path, encoding="utf-8") as f:
                        gen = _yaml.safe_load(f) or {}
                else:
                    stats = await asyncio.to_thread(os.stat, storage_dir)
                init = gen.get("init", {})
                repo_name = init.get("repo", wiki["repo"])
                repo_name = repo_name[:1].upper() + repo_name[1:] if repo_name else repo_name

                # Build auto_update status.
                repo_key = wiki["key"]
                # Token badge fields — None unless this wiki stores a token.
                token_state_val: Optional[str] = None
                token_days_left_val: Optional[int] = None
                if repo_key in secret_meta_by_key:
                    _tst = _token_state(secret_meta_by_key[repo_key])
                    token_state_val = _tst["state"]
                    token_days_left_val = _tst["days_left"]
                sched = schedule_by_key.get(repo_key)
                auto_update: Optional[AutoUpdateStatus] = None
                if sched is not None:
                    next_run_at: Optional[str] = None
                    try:
                        from croniter import croniter
                        from datetime import timezone
                        ci = croniter(sched.cron, datetime.now(tz=timezone.utc))
                        next_run_at = ci.get_next(datetime).isoformat()
                    except Exception:
                        pass
                    # Look up last STALE_UPDATE job for this repo.
                    last_jobs = await _store.list_jobs(
                        repo_key=repo_key, job_type=_JobType.STALE_UPDATE, limit=1,
                    )
                    last_job = last_jobs[0] if last_jobs else None
                    auto_update = AutoUpdateStatus(
                        enabled=sched.enabled,
                        cron=sched.cron,
                        next_run_at=next_run_at,
                        last_run_at=last_job.completed_at if last_job else None,
                        last_run_status=last_job.status.value if last_job else None,
                    )

                # Card stat chips (2026-07-10). Each count is best-effort:
                # a failure leaves it None and the card omits that chip —
                # never breaks the listing.
                page_count_val, module_count_val = _wiki_page_module_counts(storage_dir)

                # Live-generation badge (2026-07-18): is a GENERATE_WIKI job
                # active for this wiki right now? Newest job decides (from the
                # ONE grouped query above — codex CR-002: no per-card N+1);
                # only non-terminal states light the badge.
                generating_val: Optional[bool] = None
                generating_pages_val: Optional[int] = None
                generating_paused_val: Optional[bool] = None
                _gj = latest_gen_by_key.get(repo_key)
                if _gj is not None and _gj.status.value in (
                        "PENDING", "RUNNING", "RATE_LIMITED"):
                    generating_val = True
                    generating_paused_val = _gj.status.value == "RATE_LIMITED"
                    try:
                        _prog = json.loads(_gj.progress or "{}")
                        generating_pages_val = _prog.get("pages_completed")
                    except Exception:  # noqa: BLE001
                        pass
                faq_count_val: Optional[int] = None
                if _faq_store is not None:
                    try:
                        # 'served' is the store's published-lifecycle value —
                        # "published" matched nothing, so this chip was always
                        # empty (codex U16 consult find).
                        _pub = await _faq_store.list_clusters(repo_key, status="served")
                        faq_count_val = len(_pub)
                    except Exception:  # noqa: BLE001 — fail-open per count
                        faq_count_val = None

                project_entries.append(
                    ProcessedProjectEntry(
                        id=wiki["key"],
                        owner=wiki["owner"],
                        repo=wiki["repo"],
                        name=f"{wiki['owner']}/{wiki['repo']}",
                        repo_type=wiki["repo_type"],
                        submittedAt=int(stats.st_mtime * 1000),
                        language=wiki["language"],
                        # Phase 4 E: human-readable branch on every entry
                        # so the UI can round-trip identity (link, delete,
                        # filter). list_all_wikis already includes it.
                        branch=wiki_branch,
                        # P4: subfolder scope from generation.yaml init block;
                        # whole-repo wikis carry "" / absent → None.
                        subfolder=init.get("subfolder") or None,
                        title=repo_name,
                        description=gen.get("description") or wiki["repo"],
                        git=gen.get("git"),
                        # The REAL remote captured at generation time. Without
                        # it the card link carries no repo_url and the repo
                        # page synthesizes https://github.com/{owner}/{repo} —
                        # the wrong host for every github-labeled self-hosted
                        # wiki (provider-diff review B5). Never synthesized
                        # here: absent stays absent.
                        repo_url=(gen.get("git") or {}).get("remote_url"),
                        # local_path must be the CLONE ROOT, not the analysis
                        # root: for a subfolder-scoped wiki `init.repo_path` is
                        # the scope_root (clone/<subfolder>), so pairing it with
                        # `?subfolder=` in the UI link would double-apply the
                        # subfolder (clone/<sub>/<sub>) and break regen. Prefer
                        # `init.clone_root` (persisted for scoped wikis); fall
                        # back to repo_path for whole-repo wikis where
                        # clone_root == repo_path (byte-identical).
                        local_path=init.get("clone_root") or init.get("repo_path"),
                        auto_update=auto_update,
                        token_state=token_state_val,
                        token_days_left=token_days_left_val,
                        page_count=page_count_val,
                        module_count=module_count_val,
                        faq_count=faq_count_val,
                        generating=generating_val,
                        generating_pages=generating_pages_val,
                        generating_paused=generating_paused_val,
                    )
                )
            except Exception as e:
                logger.error(f"Error reading wiki {wiki['key']}: {e}")
                continue

        project_entries.sort(key=lambda p: p.submittedAt, reverse=True)
        logger.info(f"Found {len(project_entries)} processed project entries.")
        return project_entries

    except Exception as e:
        logger.error(f"Error listing processed projects from {wiki_cache_dir}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list processed projects from server cache.")

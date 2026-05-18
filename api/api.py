import os
import logging
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from typing import List, Optional, Dict, Any, Literal
import json
from datetime import datetime
from pydantic import BaseModel, Field
import asyncio

# Configure logging
from api.logging_config import setup_logging

setup_logging()
logger = logging.getLogger(__name__)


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

    store = JobStore()
    await store.reconcile_on_startup()

    executor = JobExecutor(store)
    scheduler = JobScheduler(store)

    exec_task = asyncio.create_task(executor.run(), name="job-executor")
    sched_task = asyncio.create_task(scheduler.run(), name="job-scheduler")

    _app.state.store = store
    _app.state.executor = executor
    _app.state.scheduler = scheduler

    try:
        yield
    finally:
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

# Helper function to get the prelude cache root path
def get_prelude_default_root_path():
    return os.path.expanduser(os.path.join("~", ".prelude"))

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
    title: Optional[str] = None  # wiki_structure.title from manifest
    description: Optional[str] = None  # wiki_structure.description
    git: Optional[Dict[str, Any]] = None  # Git metadata captured at generation time
    repo_url: Optional[str] = None   # remote URL for github/gitlab/bitbucket repos
    local_path: Optional[str] = None  # absolute path for local repos
    auto_update: Optional[AutoUpdateStatus] = None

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
    """
    repo: RepoInfo
    language: str
    wiki_structure: WikiStructureModel
    generated_pages: Dict[str, WikiPage]
    provider: str
    model: str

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
async def wiki_generate(request: WikiGenerateRequest):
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
    repo_key = make_repo_key(
        request.repo_type, request.owner, request.repo, request.language
    )
    params = request.model_dump(exclude_none=False)

    # force_rebuild is a one-shot pre-job operation: purge artifacts now,
    # then drop the flag before storing params so resume/retry never re-purges.
    if params.pop("force_rebuild", False):
        from api.jobs.generate_wiki import _purge_repo_artifacts
        _purge_repo_artifacts(request.repo_type, request.owner, request.repo, request.language)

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
                "existing_params": exc.existing_params,
            },
        )

    # Persist filters only after the job is accepted, so stored filters always
    # match the job that actually owns this run (not a 409-rejected request).
    await asyncio.to_thread(
        wiki_storage.save_file_filters,
        request.owner, request.repo, request.repo_type, request.language,
        {
            "excluded_dirs": request.excluded_dirs or "",
            "excluded_files": request.excluded_files or "",
            "included_dirs": request.included_dirs or "",
            "included_files": request.included_files or "",
        },
    )

    return {"job_id": job.job_id, "status": job.status.value.lower()}


@app.get("/api/wiki/status/{job_id}")
async def wiki_status(job_id: str):
    """Status of a wiki generation job.

    Authority follows the SCHEDULER.md "Authority" boundary contract:
    completion is derived from disk artifacts (manifest + page files),
    not from progress.pages_done. progress is used for current_step
    and the progress bar.

    Falls back to the legacy in-memory WikiJob for jobs that predate
    the new system (e.g. left over in _jobs across the cutover).
    """
    store = _get_store()
    job = await store.get_job(job_id)

    # Legacy fallback: jobs created before the cutover live only in
    # wiki_generator._jobs. Keep returning the old shape for them.
    if job is None:
        from api.wiki_generator import get_job_status as _legacy
        legacy = _legacy(job_id)
        if not legacy:
            raise HTTPException(status_code=404, detail="Job not found")
        return _legacy_status_response(legacy)

    progress = JobProgress.from_json(job.progress)
    repo_type, owner, repo, language = parse_repo_key(job.repo_key)

    # Read manifest from disk — wiki_structure is not on PreludeJob.
    from api import wiki_storage
    manifest = wiki_storage.read_manifest(owner, repo, repo_type, language) or {}
    wiki_structure = manifest.get("wiki_structure", {})

    completed_pages: dict = {}
    for page in wiki_structure.get("pages", []):
        content = wiki_storage.read_page(
            owner, repo, repo_type, language, page["id"]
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


def _legacy_status_response(job) -> dict:
    """Reproduce the pre-cutover response shape for in-memory WikiJob rows."""
    return {
        "job_id": job.job_id,
        "status": job.status.value,
        "progress_pct": job.progress_pct,
        "pages_total": job.pages_total,
        "pages_completed": job.pages_completed,
        "current_step": job.current_step,
        "error": job.error,
        "wiki_structure": job.wiki_structure,
        "completed_pages": {
            pid: {
                "id": pid,
                "title": ps.title,
                "content": ps.content or "",
                "filePaths": next(
                    (p.get("filePaths", []) for p in (job.wiki_structure or {})
                     .get("pages", []) if p["id"] == pid), [],
                ),
                "importance": next(
                    (p.get("importance", "medium") for p in (job.wiki_structure or {})
                     .get("pages", []) if p["id"] == pid), "medium",
                ),
                "relatedPages": next(
                    (p.get("relatedPages", []) for p in (job.wiki_structure or {})
                     .get("pages", []) if p["id"] == pid), [],
                ),
            }
            for pid, ps in job.pages.items()
            if ps.status == "completed" and ps.content
        },
    }


@app.delete("/api/wiki/jobs/{job_id}")
async def wiki_cancel(job_id: str):
    """Cancel a wiki generation job in any cancellable state."""
    store = _get_store()
    executor = _get_executor()
    job = await store.get_job(job_id)

    if job is None:
        # Fall through to the legacy cancel path for pre-cutover jobs.
        from api.wiki_generator import cancel_job as _legacy_cancel
        ok = await _legacy_cancel(job_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Job not found")
        return {"status": "cancelled"}

    if executor is not None:
        ok = await executor.cancel(job_id)
        if not ok:
            raise HTTPException(
                status_code=409,
                detail=f"Job is in non-cancellable state: {job.status.value}",
            )
        return {"status": "cancelled"}

    # No executor wired (running outside lifespan, e.g. some tests):
    # do a direct DB transition for PENDING/RATE_LIMITED.
    from api.job_model import now_aware as _now
    if job.status in (JobStatus.PENDING, JobStatus.RATE_LIMITED):
        await store.transition(job_id, JobStatus.CANCELLED, completed_at=_now())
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


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job_endpoint(job_id: str):
    return await wiki_cancel(job_id)


from pydantic import BaseModel as _JobsBaseModel


class _TriggerBody(_JobsBaseModel):
    repo_key: str
    params: Optional[Dict[str, Any]] = None
    priority: Optional[str] = None  # "URGENT" | "HIGH" | "NORMAL"
    force_rebuild: bool = False  # purge all wiki artifacts before triggering


@app.post("/api/jobs/trigger/{job_type}")
async def trigger_job(job_type: str, body: _TriggerBody):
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
    if "provider" not in merged_params:
        merged_params["provider"] = os.environ.get(
            "PRELUDE_DEFAULT_PROVIDER", "claude-code-subscription",
        )

    # force_rebuild: cancel any active job, purge the cache, then create fresh.
    # Also pop from merged_params in case it leaked in via body.params.
    merged_params.pop("force_rebuild", None)
    if body.force_rebuild:
        for active_job in await store.get_active_jobs(jt, body.repo_key):
            try:
                await wiki_cancel(active_job.job_id)
            except Exception:
                pass
            # Force DB transition immediately so create_job doesn't see it as active
            try:
                from api.job_model import now_aware as _now_aware
                await store.transition(active_job.job_id, JobStatus.CANCELLED,
                                       completed_at=_now_aware())
            except Exception:
                pass
        from api.jobs.generate_wiki import _purge_repo_artifacts
        try:
            rt, ow, rp, lg = parse_repo_key(body.repo_key)
            _purge_repo_artifacts(rt, ow, rp, lg)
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
            repo_key=body.repo_key,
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
                "existing_params": exc.existing_params,
            },
        )
    return {"job_id": job.job_id, "status": job.status.value.lower()}


@app.post("/api/jobs/{job_id}/resume")
async def resume_job(job_id: str):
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
    return {"status": "pending"}


# --- Schedule endpoints ---

@app.get("/api/schedules")
async def list_schedules():
    store = _get_store()
    rows = await store.list_schedules()
    return [
        {
            "id": s.id, "job_type": s.job_type.value, "repo_key": s.repo_key,
            "cron": s.cron, "enabled": s.enabled, "params": s.params,
            "last_fired": s.last_fired,
        }
        for s in rows
    ]


from pydantic import BaseModel as _SchedBaseModel


class _SchedulePatch(_SchedBaseModel):
    cron: Optional[str] = None
    enabled: Optional[bool] = None


@app.delete("/api/schedules/{job_type}/{repo_key}")
async def delete_schedule(job_type: str, repo_key: str):
    """Delete a schedule. 404 if no schedule exists for that
    (job_type, repo_key). Does not cancel in-flight jobs already
    created by the schedule."""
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
    return {"status": "deleted"}


@app.put("/api/schedules/{job_type}/{repo_key}")
async def update_schedule(job_type: str, repo_key: str, patch: _SchedulePatch):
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
        return {"status": "created", "cron": cron_to_use, "auto_assigned": patch.cron is None}

    await store.update_schedule(
        target.id, cron=patch.cron, enabled=patch.enabled,
    )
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
        # for consumer convenience. May contain repo-specific knobs
        # (custom_guidance, excluded_dirs, etc.) but no secrets — the
        # token field is filtered before storage.
        "params": json.loads(job.params) if job.params else {},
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
    read_guidance_file, write_guidance_file, guidance_file_path, MAX_GUIDANCE_BYTES,
)


class GuidanceSaveRequest(_GBaseModel):
    owner: str
    repo: str
    repo_type: str
    text: str


@app.get("/api/wiki/guidance")
async def wiki_guidance_get(owner: str, repo: str, repo_type: str):
    """Read stored guidance for the given repo identity."""
    if not (owner and repo and repo_type):
        raise HTTPException(status_code=400, detail="owner, repo, and repo_type required")
    text = read_guidance_file(repo_type, owner, repo)
    path = str(guidance_file_path(repo_type, owner, repo))
    return {"text": text, "path": path, "exists": bool(text)}


@app.post("/api/wiki/guidance")
async def wiki_guidance_save(body: GuidanceSaveRequest):
    """Save stored guidance for the given repo identity."""
    if not (body.owner and body.repo and body.repo_type):
        raise HTTPException(status_code=400, detail="owner, repo, and repo_type required")
    if len(body.text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
        raise HTTPException(status_code=400, detail=f"Guidance exceeds {MAX_GUIDANCE_BYTES} bytes")
    try:
        path = write_guidance_file(body.repo_type, body.owner, body.repo, body.text)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save: {e}")
    return {"status": "saved", "path": str(path), "bytes": len(body.text.encode("utf-8"))}


class GuidanceRegenerateRequest(_GBaseModel):
    owner: str
    repo: str
    repo_type: str
    language: str = "en"
    local_path: Optional[str] = None
    text: str                                   # new guidance (may be empty)
    provider: str = "claude-code-subscription"
    model: str = "sonnet"
    # Tier-driven (replaces the old is_comprehensive / deep_mode).
    # Default "large" reproduces today's WebService generation shape.
    tier: str = "large"
    page_count: Optional[str] = None


@app.post("/api/wiki/guidance/regenerate")
async def wiki_guidance_regenerate(body: GuidanceRegenerateRequest):
    """Save guidance + archive existing cache + start a fresh generation job."""
    if len(body.text.encode("utf-8")) > MAX_GUIDANCE_BYTES:
        raise HTTPException(status_code=400, detail=f"Guidance exceeds {MAX_GUIDANCE_BYTES} bytes")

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

    # 2) Archive current cache (move aside, prune to 10)
    archive_path = await asyncio.to_thread(
        wiki_storage.archive_wiki, body.owner, body.repo, body.repo_type, body.language,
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
        local_path=body.local_path,
        provider=body.provider,
        model=body.model,
        language=body.language,
        tier=body.tier,
        page_count=body.page_count,
        custom_guidance=body.text or None,
    )
    new_job_id = await start_generation(gen_req)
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
    """Parse a wiki key — delegates to the canonical parse_repo_key."""
    try:
        return _parse_repo_key(key)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid wiki key. Expected 'repo_type__owner__repo__language', got: {key}",
        )


@app.get("/api/wiki/lookup/list")
async def wiki_lookup_list_all():
    """List all wikis available on this server."""
    return {"wikis": _ws.list_all_wikis()}


@app.get("/api/wiki/lookup/list/{key}")
async def wiki_lookup_list(key: str):
    """
    Get the wiki index for a specific wiki key.
    Returns the structure (titles, descriptions, page ids, packages) without page content.
    Key format: repo_type__owner__repo__language (e.g., local__local__fortincm_webservice__en)
    """
    repo_type, owner, repo, language = _parse_wiki_key(key)
    manifest = _ws.read_manifest(owner, repo, repo_type, language)
    if not manifest:
        raise HTTPException(status_code=404, detail=f"Wiki not found: {key}")
    return manifest


@app.get("/api/wiki/lookup/page/{key}/{page_id}", response_class=PlainTextResponse)
async def wiki_lookup_page(key: str, page_id: str):
    """
    Get a single page's markdown content by wiki key and page id.
    Returns raw markdown (text/markdown content type).
    """
    repo_type, owner, repo, language = _parse_wiki_key(key)
    content = _ws.read_page(owner, repo, repo_type, language, page_id)
    if content is None:
        raise HTTPException(status_code=404, detail=f"Page not found: {page_id}")
    return PlainTextResponse(content=content, media_type="text/markdown")


@app.get("/api/wiki/lookup/search/{key}")
async def wiki_lookup_search(
    key: str,
    q: str = Query(..., description="Search query"),
    limit: int = Query(20, description="Max results"),
):
    """
    Search across all page .md files in a wiki.
    Returns a list of matches with snippets, sorted by match count.
    """
    repo_type, owner, repo, language = _parse_wiki_key(key)
    results = _ws.search_pages(owner, repo, repo_type, language, q, max_results=limit)
    return {"query": q, "results": results, "total": len(results)}

# --- Wiki Cache Helper Functions ---

from api import wiki_storage

WIKI_CACHE_DIR = os.path.join(get_prelude_default_root_path(), "wikicache")
os.makedirs(WIKI_CACHE_DIR, exist_ok=True)


def _legacy_json_path(owner: str, repo: str, repo_type: str, language: str) -> str:
    """Path to an old-format single-JSON cache file (for backward-compat migration)."""
    filename = f"prelude_cache_{repo_type}_{owner}_{repo}_{language}.json"
    return os.path.join(WIKI_CACHE_DIR, filename)


async def read_wiki_cache(owner: str, repo: str, repo_type: str, language: str) -> Optional[WikiCacheData]:
    """
    Read wiki cache from file-based storage.
    Falls back to auto-migrating old-format single-JSON caches.
    """
    # Try the new file-based format first
    data = wiki_storage.read_full_wiki(owner, repo, repo_type, language)
    if data:
        try:
            return WikiCacheData(**data)
        except Exception as e:
            logger.error(f"Error parsing wiki cache from storage: {e}")
            return None

    # Fallback: legacy single-JSON file — migrate it to the new format
    legacy_path = _legacy_json_path(owner, repo, repo_type, language)
    if os.path.exists(legacy_path):
        logger.info(f"Migrating legacy cache: {legacy_path}")
        try:
            wiki_storage.migrate_legacy_json(legacy_path, owner, repo, repo_type, language)
            data = wiki_storage.read_full_wiki(owner, repo, repo_type, language)
            if data:
                return WikiCacheData(**data)
        except Exception as e:
            logger.error(f"Migration failed for {legacy_path}: {e}")

    return None


async def save_wiki_cache(data: WikiCacheRequest) -> bool:
    """Save wiki cache using multi-module storage layout."""
    import json as _json
    try:
        owner = data.repo.owner
        repo = data.repo.repo
        repo_type = data.repo.type
        lang = data.language

        storage_dir = wiki_storage.get_storage_dir(owner, repo, repo_type, lang)
        wiki_storage.update_generation_yaml_safe(
            storage_dir,
            updates={"init": {"owner": owner, "repo": repo,
                               "repo_type": repo_type, "language": lang}},
        )

        # Use repo name as the module name (single synthetic-root convention)
        mod_dir = os.path.join(storage_dir, "modules", repo)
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

@app.get("/api/wiki_cache", response_model=Optional[WikiCacheData])
async def get_cached_wiki(
    owner: str = Query(..., description="Repository owner"),
    repo: str = Query(..., description="Repository name"),
    repo_type: str = Query(..., description="Repository type (e.g., github, gitlab)"),
    language: str = Query(..., description="Language of the wiki content")
):
    """
    Retrieves cached wiki data (structure and generated pages) for a repository.
    """
    # Language validation
    supported_langs = configs["lang_config"]["supported_languages"]
    if not supported_langs.__contains__(language):
        language = configs["lang_config"]["default"]

    logger.info(f"Attempting to retrieve wiki cache for {owner}/{repo} ({repo_type}), lang: {language}")
    cached_data = await read_wiki_cache(owner, repo, repo_type, language)
    if cached_data:
        return cached_data
    else:
        # Return 200 with null body if not found, as frontend expects this behavior
        # Or, raise HTTPException(status_code=404, detail="Wiki cache not found") if preferred
        logger.info(f"Wiki cache not found for {owner}/{repo} ({repo_type}), lang: {language}")
        return None

@app.post("/api/wiki_cache")
async def store_wiki_cache(request_data: WikiCacheRequest):
    """
    Stores generated wiki data (structure and pages) to the server-side cache.
    """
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
    excluded_dirs: Optional[str] = None
    excluded_files: Optional[str] = None
    included_dirs: Optional[str] = None
    included_files: Optional[str] = None


@app.post("/api/wiki/filters")
async def save_wiki_filters(request: WikiFiltersRequest):
    """Persist file filters to generation.yaml immediately on Generate click.

    Called before job creation so filters survive a page refresh during a
    long-running generation.  generation.yaml is the authoritative store;
    manifest.json is output metadata updated only at job completion.
    """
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
        )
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
    authorization_code: Optional[str] = Query(None, description="Authorization code")
):
    """
    Deletes a specific wiki cache from the file system.
    """
    # Language validation
    supported_langs = configs["lang_config"]["supported_languages"]
    if not supported_langs.__contains__(language):
        raise HTTPException(status_code=400, detail="Language is not supported")

    if WIKI_AUTH_MODE:
        logger.info("check the authorization code")
        if not authorization_code or WIKI_AUTH_CODE != authorization_code:
            raise HTTPException(status_code=401, detail="Authorization code is invalid")

    logger.info(f"Attempting to delete wiki cache for {owner}/{repo} ({repo_type}), lang: {language}")

    # Delete new file-based storage
    deleted = wiki_storage.delete_wiki(owner, repo, repo_type, language)

    # Also delete legacy single-JSON file if it exists
    legacy_path = _legacy_json_path(owner, repo, repo_type, language)
    if os.path.exists(legacy_path):
        try:
            os.remove(legacy_path)
            deleted = True
        except Exception as e:
            logger.warning(f"Failed to delete legacy cache: {e}")

    # Delete any associated STALE_UPDATE schedule so the auto-update
    # job does not fire for a wiki that no longer exists.
    from api.job_model import make_repo_key, JobType
    repo_key = make_repo_key(repo_type, owner, repo, language)
    store = _get_store()
    try:
        schedules = await store.list_schedules()
        for sched in schedules:
            if sched.repo_key == repo_key and sched.job_type == JobType.STALE_UPDATE:
                await store.delete_schedule(sched.id)
                logger.info(f"Deleted STALE_UPDATE schedule {sched.id} for {repo_key}")
    except Exception as e:
        logger.warning(f"Failed to clean up schedule for {repo_key}: {e}")

    if deleted:
        return {"message": f"Wiki cache for {owner}/{repo} ({language}) deleted successfully"}
    else:
        raise HTTPException(status_code=404, detail="Wiki cache not found")

@app.get("/health")
async def health_check():
    """Health check endpoint for Docker and monitoring"""
    return {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "service": "prelude-api"
    }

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
@app.get("/api/processed_projects", response_model=List[ProcessedProjectEntry])
async def get_processed_projects():
    """
    Lists all processed projects found in the wiki cache directory.
    Scans the new file-based storage layout (one directory per wiki).
    """
    project_entries: List[ProcessedProjectEntry] = []

    try:
        if not os.path.exists(WIKI_CACHE_DIR):
            logger.info(f"Cache directory {WIKI_CACHE_DIR} not found. Returning empty list.")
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

        for wiki in wikis:
            try:
                import yaml as _yaml
                storage_dir = wiki_storage.get_storage_dir(
                    wiki["owner"], wiki["repo"], wiki["repo_type"], wiki["language"]
                )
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

                project_entries.append(
                    ProcessedProjectEntry(
                        id=wiki["key"],
                        owner=wiki["owner"],
                        repo=wiki["repo"],
                        name=f"{wiki['owner']}/{wiki['repo']}",
                        repo_type=wiki["repo_type"],
                        submittedAt=int(stats.st_mtime * 1000),
                        language=wiki["language"],
                        title=repo_name,
                        description=gen.get("description") or wiki["repo"],
                        git=gen.get("git"),
                        local_path=init.get("repo_path"),
                        auto_update=auto_update,
                    )
                )
            except Exception as e:
                logger.error(f"Error reading wiki {wiki['key']}: {e}")
                continue

        project_entries.sort(key=lambda p: p.submittedAt, reverse=True)
        logger.info(f"Found {len(project_entries)} processed project entries.")
        return project_entries

    except Exception as e:
        logger.error(f"Error listing processed projects from {WIKI_CACHE_DIR}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list processed projects from server cache.")

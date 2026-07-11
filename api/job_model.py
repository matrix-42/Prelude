"""Job-system data model.

Pure data classes, enums, and exceptions. No I/O. The store, executor, and
scheduler all import from here. See docs/SCHEDULER.md for the design.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9 fallback (we require 3.11+ but be safe)
    ZoneInfo = None  # type: ignore


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------

def system_tz() -> Any:
    """Resolve the configured system timezone.

    Reads PRELUDE_TIMEZONE (IANA name) and falls back to the host's local
    timezone. Returns a tzinfo-compatible object.
    """
    name = os.environ.get("PRELUDE_TIMEZONE")
    if name and ZoneInfo is not None:
        return ZoneInfo(name)
    # Fall back to local timezone from a naive datetime → aware via astimezone().
    return datetime.now().astimezone().tzinfo or timezone.utc


def now_aware() -> datetime:
    """Aware datetime in the configured system timezone."""
    return datetime.now(tz=system_tz())


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class JobType(str, Enum):
    GENERATE_WIKI = "GENERATE_WIKI"
    STALE_UPDATE  = "STALE_UPDATE"
    # Global singleton job that reconciles reported wiki<->source conflicts
    # (see docs/CONFLICT_FEEDBACK_DESIGN.md). Keyed by a sentinel repo_key.
    CONFLICT_RECONCILE = "CONFLICT_RECONCILE"
    FAQ_MAINTENANCE = "FAQ_MAINTENANCE"


class JobStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    RATE_LIMITED = "RATE_LIMITED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TriggerType(str, Enum):
    MANUAL = "MANUAL"
    SCHEDULED = "SCHEDULED"
    RATE_LIMIT_RESUME = "RATE_LIMIT_RESUME"
    RETRY = "RETRY"


class Priority(int, Enum):
    URGENT = 0
    HIGH = 1
    NORMAL = 2


# Valid status transitions. (from, to) pairs.
VALID_TRANSITIONS: set[tuple[JobStatus, JobStatus]] = {
    (JobStatus.PENDING, JobStatus.RUNNING),
    (JobStatus.PENDING, JobStatus.CANCELLED),
    (JobStatus.RUNNING, JobStatus.COMPLETED),
    (JobStatus.RUNNING, JobStatus.FAILED),
    (JobStatus.RUNNING, JobStatus.CANCELLED),
    (JobStatus.RUNNING, JobStatus.RATE_LIMITED),
    (JobStatus.RUNNING, JobStatus.PENDING),         # RetryableError path
    (JobStatus.RATE_LIMITED, JobStatus.PENDING),
    (JobStatus.RATE_LIMITED, JobStatus.CANCELLED),
}

TERMINAL_STATUSES: set[JobStatus] = {
    JobStatus.COMPLETED,
    JobStatus.FAILED,
    JobStatus.CANCELLED,
}

ACTIVE_STATUSES: set[JobStatus] = {
    JobStatus.PENDING,
    JobStatus.RUNNING,
    JobStatus.RATE_LIMITED,
}


# ---------------------------------------------------------------------------
# Progress / event payloads
# ---------------------------------------------------------------------------

@dataclass
class StepRecord:
    step: str
    status: str  # "running" | "completed" | "failed"
    started_at: str  # ISO 8601 with offset
    duration_s: Optional[float] = None


@dataclass
class JobProgress:
    steps_total: int = 0
    steps_done: int = 0
    current_step: str = ""
    step_log: list[StepRecord] = field(default_factory=list)
    # GENERATE_WIKI carries page-level state for the legacy /wiki/status endpoint.
    pages_total: int = 0
    pages_completed: int = 0
    pages_done: list[str] = field(default_factory=list)
    summary: str | None = None

    @property
    def pct(self) -> float:
        return self.steps_done / self.steps_total if self.steps_total else 0.0

    def to_json(self) -> str:
        d = {
            "steps_total": self.steps_total,
            "steps_done": self.steps_done,
            "current_step": self.current_step,
            "step_log": [vars(s) for s in self.step_log],
            "pages_total": self.pages_total,
            "pages_completed": self.pages_completed,
            "pages_done": self.pages_done,
        }
        if self.summary is not None:
            d["summary"] = self.summary
        return json.dumps(d)

    @classmethod
    def from_json(cls, raw: str | None) -> "JobProgress":
        if not raw:
            return cls()
        d = json.loads(raw)
        return cls(
            steps_total=d.get("steps_total", 0),
            steps_done=d.get("steps_done", 0),
            current_step=d.get("current_step", ""),
            step_log=[StepRecord(**s) for s in d.get("step_log", [])],
            pages_total=d.get("pages_total", 0),
            pages_completed=d.get("pages_completed", 0),
            pages_done=list(d.get("pages_done", [])),
            summary=d.get("summary"),
        )


@dataclass
class ResumeState:
    """Decision snapshot fed to a handler on resume.

    `modules_done` is authoritative (from generation.yaml). `pages_done` is
    advisory and only populated for the in-progress module — see
    `reconstruct_resume_state` in jobs/generate_wiki.py.
    """
    modules_done: set[str] = field(default_factory=set)
    pages_done: set[str] = field(default_factory=set)
    current_module: Optional[str] = None


# ---------------------------------------------------------------------------
# PreludeJob
# ---------------------------------------------------------------------------

@dataclass
class PreludeJob:
    job_id: str
    job_type: JobType
    repo_key: str
    params_hash: str
    trigger: TriggerType
    priority: Priority
    status: JobStatus
    provider: str
    params: str = "{}"             # JSON
    resume_context: Optional[str] = None  # JSON
    progress: str = "{}"           # JSON
    retry_count: int = 0
    requeue_count: int = 0
    error: Optional[str] = None
    created_at: str = ""           # ISO 8601 with offset
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    retry_at: Optional[str] = None  # set on RATE_LIMITED *and* on backoff-PENDING

    def params_dict(self) -> dict:
        return json.loads(self.params or "{}")

    def progress_obj(self) -> JobProgress:
        return JobProgress.from_json(self.progress)

    def resume_dict(self) -> dict:
        return json.loads(self.resume_context or "{}")


# ---------------------------------------------------------------------------
# Schedule / quota / event
# ---------------------------------------------------------------------------

@dataclass
class JobSchedule:
    id: int
    job_type: JobType
    repo_key: str
    cron: str
    enabled: bool = True
    params: str = "{}"
    last_fired: Optional[str] = None


@dataclass
class JobEvent:
    id: int
    job_id: str
    ts: str
    kind: str       # "transition" | "step" | "progress" | "error"
    payload: str    # JSON


@dataclass
class QuotaState:
    provider: str
    available: bool = True
    reset_at: Optional[str] = None


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class InvalidTransitionError(Exception):
    """Attempted state transition is not allowed by the state machine."""


class PoisonPillError(Exception):
    """A job exceeded POISON_PILL_CAP requeues from RATE_LIMITED. The store
    routes it to FAILED automatically; this exception is raised to callers
    that asked for a normal RATE_LIMITED → PENDING transition."""


class IdempotencyConflict(Exception):
    """Active job exists for (job_type, repo_key) with a different params_hash.

    The HTTP layer maps this to 409 with the existing job's id and params.
    """

    def __init__(self, existing_job_id: str, existing_params: dict):
        super().__init__(
            f"Active job {existing_job_id} exists with different params"
        )
        self.existing_job_id = existing_job_id
        self.existing_params = existing_params


class RateLimitError(Exception):
    """Provider rate-limit hit. Carries scope + retry hint.

    Handlers MUST call `store.update_resume_context()` before raising this.
    `transition()` enforces the contract.
    """

    def __init__(
        self,
        *,
        retry_at: Optional[datetime] = None,
        scope: str = "provider",     # "global" | "provider" | "job"
        provider: str,
        message: str = "",
    ):
        super().__init__(message or f"rate limit ({scope})")
        self.retry_at = retry_at
        self.scope = scope
        self.provider = provider


class RetryableError(Exception):
    """Transient failure (network blip, 5xx, etc.). Executor re-queues the
    job with backoff_delay(retry_count). Routes to FAILED after
    PRELUDE_RETRY_MAX attempts."""


# ---------------------------------------------------------------------------
# Repo key + params hash
# ---------------------------------------------------------------------------

import hashlib
import re
import unicodedata


def branch_id(branch: str) -> str:
    """Stable, URL/filesystem-safe identifier for a branch name.

    Branch names can contain '/' (e.g. 'release/7.6'), Unicode, arbitrary
    length, and macOS is case-insensitive at the filesystem — none of those
    can be appended raw to a repo_key or storage path. The branch_id is a
    truncated SHA-256 of the NFC-normalized branch bytes; the RAW branch is
    stored separately in `generation.yaml` (metadata) and `params.branch`.

    Reserved branch_id 'main' (no '-' prefix) is NOT used so it can't
    collide with the literal default-branch hash.
    """
    if not branch:
        raise ValueError("branch_id requires a non-empty branch name")
    norm = unicodedata.normalize("NFC", branch).encode("utf-8")
    return "b-" + hashlib.sha256(norm).hexdigest()[:16]


def normalize_subfolder(subfolder: Optional[str]) -> str:
    """Canonical repo-relative POSIX subfolder, or '' for the whole repo.

    Subfolder-scoped wikis (docs/SUBFOLDER_WIKI_DESIGN.md) fold the subfolder
    into the identity segment. Normalization rules (order matters):
      - '\\' -> '/'; reject absolute / drive / UNC paths BEFORE stripping
        separators; reject any '..' segment (do not silently drop); drop '.'
        and empty segments (collapses repeats + leading './' + trailing '/').
      - Normalize FIRST, then emptiness is the canonical "whole repo".
      - NFC; do NOT lowercase (Git can hold case-distinct paths; the hash is
        exact).
    Raises ValueError on absolute/escaping paths (these must never reach identity).
    """
    if not subfolder:
        return ""
    s = subfolder.replace("\\", "/")
    stripped = s.strip("/")
    # Reject drive (C:) and absolute paths (leading '/' WITH content). A bare
    # '/' (or '//') has no content after stripping → it means the repo root =
    # whole repo ("") , not an absolute path.
    if re.match(r"^[A-Za-z]:", s) or (s.startswith("/") and stripped):
        raise ValueError(
            f"subfolder must be repo-relative, not absolute/drive: {subfolder!r}"
        )
    parts = [p for p in stripped.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"subfolder must not contain '..': {subfolder!r}")
    return unicodedata.normalize("NFC", "/".join(parts))


def scope_id(branch: str, subfolder: Optional[str] = "") -> str:
    """Identity segment for a wiki = branch + optional subfolder scope.

    **Default no-op:** an empty (or whitespace/'.'/'/') subfolder returns
    `branch_id(branch)` BYTE-FOR-BYTE — so existing whole-repo wikis keep
    identical keys and no migration is needed. A non-empty subfolder folds the
    normalized scope into the same opaque `b-<hex>` segment (shape unchanged), so
    two wikis of the same repo+branch but different subfolders get DISTINCT keys.
    """
    sub = normalize_subfolder(subfolder)
    if not sub:
        return branch_id(branch)  # identical to today — no concat, no drift
    norm = (unicodedata.normalize("NFC", branch) + "\x00" + sub).encode("utf-8")
    return "b-" + hashlib.sha256(norm).hexdigest()[:16]


def make_repo_key(
    repo_type: str, owner: str, repo: str, language: str,
    branch: str, subfolder: str = "",
) -> str:
    """Branch-aware repo identity. ALWAYS the 5-part form
    `{type}__{owner}__{repo}__{branch_id}__{language}` — two wikis for the
    same repo on different branches have DISTINCT repo_keys (jobs.db,
    storage dir, schedules, lookup keys).

    Branch-as-identity is mandatory: a missing/empty `branch` raises
    `ValueError`. There is NO branchless 4-part form anymore — every write
    path resolves the canonical branch first (`branch_resolve`), and legacy
    4-part data has been purged. This fail-closed contract guarantees no
    branchless key (and therefore no branchless storage dir) can ever be
    constructed.
    """
    if branch is None or branch == "":
        raise ValueError(
            "make_repo_key requires a non-empty branch — branchless 4-part "
            "keys are no longer supported (resolve the canonical branch first)"
        )
    # Identity safety (user decision 2026-07-10, codex-gated): the POSITIONAL
    # head fields are joined with "__" WITHOUT escaping and must be recovered by
    # `split("__", 4)`, so a "__" in any of them shifts the boundaries and makes
    # two distinct repos collide onto one repo_key — and therefore one storage
    # dir / jobs.db row / schedule. Reject it fail-closed rather than silently
    # alias. GitHub owners can't contain "_", but repo names and self-hosted
    # GitLab project paths can, so this is reachable.
    #   Exempt: branch/subfolder (hashed into scope_id b-<hex>, not raw) and
    #   `language` — it is the split TAIL (parts[4] keeps the remainder), so a
    #   "__" there still round-trips unambiguously.
    # A head field must not contain "__" AND must not start/end with "_": a
    # leading/trailing "_" fuses with an adjacent "__" separator into "___",
    # which both mis-parses and ALIASES two distinct repos onto one key
    # (owner="a_",repo="b" vs owner="a",repo="_b" → github__a___b__…). Rejecting
    # all three fully closes the raw-join collision class (codex review).
    for _name, _val in (("repo_type", repo_type), ("owner", owner),
                        ("repo", repo)):
        if _val is not None and (
            "__" in _val or _val.startswith("_") or _val.endswith("_")
        ):
            raise ValueError(
                f"make_repo_key: {_name} may not contain '__' or start/end with "
                f"'_' (repo_key uses '__' as the segment separator; adjacent "
                f"underscores collide two repos onto one key); got {_val!r}"
            )
    return f"{repo_type}__{owner}__{repo}__{scope_id(branch, subfolder)}__{language}"


_BRANCH_ID_RE = re.compile(r"^b-[0-9a-f]{8,}$")


def _try_split_5part(repo_key: str) -> Optional[tuple[str, str, str, str, str]]:
    """If the key parses as a branch-aware 5-part form
    (`type__owner__repo__b-<hex>__lang`), return its segments; else None.
    The branch_id segment has the fixed `b-<hex>` shape so we can
    disambiguate from a legacy 4-part key whose repo name contains `__`.
    """
    parts = repo_key.split("__", 4)
    if len(parts) == 5 and _BRANCH_ID_RE.match(parts[3]):
        return parts[0], parts[1], parts[2], parts[3], parts[4]
    return None


def parse_repo_key(repo_key: str) -> tuple[str, str, str, str]:
    """Parse a 5-part branch-aware repo_key into (repo_type, owner, repo,
    language), dropping the branch_id segment.

    Only the branch-aware 5-part form (`type__owner__repo__b-<hex>__lang`)
    is accepted. A legacy 4-part key raises `ValueError` — branch-as-identity
    forbids the branchless form, and accepting it would silently alias to a
    branchless storage path.
    """
    p5 = _try_split_5part(repo_key)
    if p5 is None:
        raise ValueError(
            f"malformed repo_key (expected 5-part branch-aware form): {repo_key!r}"
        )
    rt, ow, rp, _bid, lg = p5
    return rt, ow, rp, lg


def parse_repo_key_with_branch_id(
    repo_key: str,
) -> tuple[str, str, str, Optional[str], str]:
    """Like parse_repo_key but also returns the branch_id. Only the 5-part
    branch-aware form is accepted (a 4-part key raises `ValueError`). The raw
    branch NAME is not recoverable from the key (it's hashed) — look it up in
    `generation.yaml` / `params.branch` for display.
    """
    p5 = _try_split_5part(repo_key)
    if p5 is None:
        raise ValueError(
            f"malformed repo_key (expected 5-part branch-aware form): {repo_key!r}"
        )
    return p5


# Params relevant to the semantics of a GENERATE_WIKI job. Anything else
# (e.g. repo_url when local_path is set) is excluded from the idempotency
# hash because it doesn't change generated output.
GENERATE_WIKI_RELEVANT: frozenset[str] = frozenset({
    "owner", "repo", "repo_type", "language", "local_path",
    "provider", "model", "branch",
    "excluded_dirs", "excluded_files", "included_dirs", "included_files",
    "custom_guidance", "custom_guidance_save",
})

_RELEVANT_BY_TYPE: dict[JobType, frozenset[str]] = {
    JobType.GENERATE_WIKI: GENERATE_WIKI_RELEVANT,
    # Repo-less global singleton: no param is identity-relevant, so any two
    # concurrent triggers idempotency-collapse to one job (FAQ_DESIGN §3.1).
    JobType.FAQ_MAINTENANCE: frozenset(),
}


def filter_params(job_type: JobType, params: dict) -> dict:
    """Return only params that affect job semantics (used by params_hash)."""
    relevant = _RELEVANT_BY_TYPE.get(job_type)
    if relevant is None:
        # Unknown job type: hash everything to be safe.
        return dict(sorted(params.items()))
    return {k: params[k] for k in sorted(params) if k in relevant}


def params_hash(job_type: JobType, params: dict) -> str:
    """Stable SHA-256 over canonicalized, semantically-relevant params."""
    relevant = filter_params(job_type, params)
    canonical = json.dumps(relevant, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

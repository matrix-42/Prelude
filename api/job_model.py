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
    # Future: FAQ_UPDATE, CORRECTIONS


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

def make_repo_key(repo_type: str, owner: str, repo: str, language: str) -> str:
    return f"{repo_type}__{owner}__{repo}__{language}"


def parse_repo_key(repo_key: str) -> tuple[str, str, str, str]:
    """Returns (repo_type, owner, repo, language)."""
    parts = repo_key.split("__", 3)
    if len(parts) != 4:
        raise ValueError(f"malformed repo_key: {repo_key!r}")
    return parts[0], parts[1], parts[2], parts[3]


# Params relevant to the semantics of a GENERATE_WIKI job. Anything else
# (e.g. repo_url when local_path is set) is excluded from the idempotency
# hash because it doesn't change generated output.
GENERATE_WIKI_RELEVANT: frozenset[str] = frozenset({
    "owner", "repo", "repo_type", "language", "local_path",
    "provider", "model",
    "excluded_dirs", "excluded_files", "included_dirs", "included_files",
    "custom_guidance", "custom_guidance_save",
})

_RELEVANT_BY_TYPE: dict[JobType, frozenset[str]] = {
    JobType.GENERATE_WIKI: GENERATE_WIKI_RELEVANT,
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

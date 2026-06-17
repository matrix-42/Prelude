"""Value types + helpers for the wiki<->source conflict feedback store.

See docs/CONFLICT_FEEDBACK_DESIGN.md. The persistence methods live on
`JobStore` (the sole owner of jobs.db); this module holds the value types,
the dedup fingerprint, the pending caps, and the cap-exceeded exception so
they can be imported by both the store and the API layer.

A reported conflict is an UNTRUSTED hint: nothing here trusts client input;
the reconcile job re-verifies against source before any action.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional


class ConflictStatus(str, Enum):
    PENDING = "pending"                          # queued, not yet processed
    PROCESSING = "processing"                    # leased by a reconcile job
    DEFERRED = "deferred"                         # over a run's budget; retry next run
    RESOLVED_FIXED = "resolved_fixed"            # wiki was wrong; page edited
    DISMISSED_ALREADY_CORRECT = "dismissed_already_correct"
    DISMISSED_FALSE_ALARM = "dismissed_false_alarm"   # staleness / citation invalid
    DISMISSED_INVALID = "dismissed_invalid"      # missing page / unverifiable


# Terminal = processed; the row is "done" unless reopened on page change.
TERMINAL_CONFLICT_STATUSES: frozenset[ConflictStatus] = frozenset({
    ConflictStatus.RESOLVED_FIXED,
    ConflictStatus.DISMISSED_ALREADY_CORRECT,
    ConflictStatus.DISMISSED_FALSE_ALARM,
    ConflictStatus.DISMISSED_INVALID,
})

# Open = non-terminal; these count against the pending caps.
OPEN_CONFLICT_STATUSES: frozenset[ConflictStatus] = frozenset({
    ConflictStatus.PENDING,
    ConflictStatus.PROCESSING,
    ConflictStatus.DEFERRED,
})

_OPEN_STATUS_VALUES: tuple[str, ...] = tuple(s.value for s in OPEN_CONFLICT_STATUSES)


@dataclass
class WikiConflict:
    id: int
    repo_key: str
    page_id: str
    fingerprint: str
    status: ConflictStatus
    wiki_claim: str
    source_truth: Optional[str]
    source_ref: Optional[str]
    note: Optional[str]
    page_hash_at_report: Optional[str]
    last_checked_page_hash: Optional[str]
    seen_count: int
    created_at: str
    updated_at: str
    first_seen_at: str
    last_seen_at: str
    last_processed_at: Optional[str] = None
    processing_job_id: Optional[str] = None
    processing_started_at: Optional[str] = None
    resolution: Optional[str] = None   # JSON: {verdict, action, reason}


class ConflictCapExceeded(Exception):
    """A new conflict would exceed a configured pending cap. HTTP layer -> 429."""

    def __init__(self, scope: str, limit: int):
        super().__init__(f"conflict pending cap exceeded ({scope} >= {limit})")
        self.scope = scope
        self.limit = limit


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Pending caps (count OPEN statuses only). Env-overridable.
MAX_PENDING_PER_PAGE = _env_int("PRELUDE_CONFLICT_MAX_PER_PAGE", 20)
MAX_PENDING_PER_REPO = _env_int("PRELUDE_CONFLICT_MAX_PER_REPO", 200)
MAX_PENDING_GLOBAL = _env_int("PRELUDE_CONFLICT_MAX_GLOBAL", 5000)

# Per-field length cap, enforced again at the API layer.
MAX_FIELD_LEN = _env_int("PRELUDE_CONFLICT_MAX_FIELD_LEN", 4000)


_WS_RE = re.compile(r"\s+")


def _normalize(text: Optional[str]) -> str:
    return _WS_RE.sub(" ", (text or "").strip().lower())


_PAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def is_safe_page_id(page_id) -> bool:
    """A page id must be a flat, path-safe token. Generated page ids follow
    `<module>__<stem>` / `__repo__<stem>` using only ``[A-Za-z0-9_-]``. Reject
    anything containing a path separator, ``..``, NUL, or other characters, so
    a reporter-supplied id can never escape the pages directory when resolved
    to a file path (the path-traversal vector flagged in review)."""
    return bool(
        page_id and isinstance(page_id, str) and len(page_id) <= 512
        and "/" not in page_id and "\\" not in page_id and ".." not in page_id
        and "\x00" not in page_id and _PAGE_ID_RE.match(page_id)
    )


def conflict_fingerprint(
    page_id: str, wiki_claim: str, source_ref: Optional[str],
) -> str:
    """Stable dedup fingerprint over normalized (page_id, wiki_claim, source_ref).

    Whitespace-collapsed + lowercased so trivially-different re-reports of the
    same issue fold into one row.
    """
    canonical = "\x1f".join((
        _normalize(page_id),
        _normalize(wiki_claim),
        _normalize(source_ref),
    ))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]

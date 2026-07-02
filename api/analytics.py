"""Server-side analytics recorder — best-effort, NEVER raises into business
logic (docs/STATISTICS_SPEC.md §4).

NOT routed through audit.py: audit records operator/security actions with
different retention and volume; analytics records high-volume domain facts
in its own store (analytics.db).

Usage from an endpoint or job handler:

    from api import analytics
    await analytics.record(
        event_type=analytics.E.PAGE_DELIVERED, request=request,
        repo_key=key, page_id=page_id, bytes_value=len(content))

Every failure is swallowed and logged — a telemetry problem must never change
an endpoint response or a job outcome.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Optional

from api.analytics_store import AnalyticsStore

logger = logging.getLogger(__name__)


class E:
    """Server-observed event types (must exist in analytics_store's
    SERVER_EVENT_TYPES / dual-class set)."""
    WIKI_RESOLVE = "wiki.resolve"
    CATALOG_LISTED = "wiki.catalog_listed"
    MANIFEST_DELIVERED = "wiki.manifest_delivered"
    PAGE_DELIVERED = "wiki.page_delivered"
    SEARCH_SERVED = "wiki.search_served"
    PACKAGE_DOWNLOADED = "skill.package_downloaded"

    GENERATION_STARTED = "generation.started"
    GENERATION_COMPLETED = "generation.completed"
    GENERATION_FAILED = "generation.failed"

    STALE_STARTED = "stale_update.started"
    STALE_PAGES_SELECTED = "stale_update.pages_selected"
    STALE_PAGE_UPDATED = "stale_update.page_updated"
    STALE_PAGE_UNCHANGED = "stale_update.page_unchanged"
    STALE_PAGE_FAILED = "stale_update.page_failed"
    STALE_PAGE_REJECTED = "stale_update.page_rejected"
    STALE_COMPLETED = "stale_update.completed"
    STALE_FAILED = "stale_update.failed"
    COMMITS_OBSERVED = "commits.observed"
    COMMITS_INCORPORATED = "commits.incorporated"
    SOURCE_CHANGES_OBSERVED = "source_changes.observed"

    CONFLICT_REPORTED = "conflict.reported"
    CONFLICT_RESOLVED = "conflict.resolved"
    CONFLICT_DEFERRED = "conflict.deferred"
    RECONCILE_STARTED = "conflict_reconcile.started"
    RECONCILE_QUEUE = "conflict_reconcile.queue_observed"
    RECONCILE_COMPLETED = "conflict_reconcile.completed"
    RECONCILE_FAILED = "conflict_reconcile.failed"


# Store cache keyed by RESOLVED db path — per-test env isolation keeps
# working (each tmp_path gets its own instance), while steady-state prod
# reuses one instance.
_stores: dict = {}


def _store() -> AnalyticsStore:
    path = os.environ.get("PRELUDE_ANALYTICS_DB_PATH",
                          os.path.expanduser("~/.prelude/analytics.db"))
    s = _stores.get(path)
    if s is None:
        s = AnalyticsStore(db_path=path)
        _stores[path] = s
    return s


def _correlation_from_request(request) -> dict:
    """Pull the skill's correlation headers (set by prelude.sh sync)."""
    out: dict = {}
    try:
        if request is None:
            return out
        iid = request.headers.get("X-Prelude-Interaction-ID")
        inst = request.headers.get("X-Prelude-Installation-ID")
        if iid:
            out["interaction_id"] = iid
        if inst:
            out["installation_id"] = inst
    except Exception:
        pass
    return out


def _repo_dims_from_key(repo_key: Optional[str]) -> dict:
    """Recover readable repo dimensions from a 5-part key (best-effort)."""
    if not repo_key:
        return {}
    try:
        from api.job_model import parse_repo_key
        rt, ow, rp, lg = parse_repo_key(repo_key)
        return {"repo_type": rt, "repo_owner": ow, "repo_name": rp,
                "language": lg}
    except Exception:
        return {}


async def record(*, event_type: str,
                 request=None,
                 source: str = "api",
                 domain: str = "prelude",
                 repo_key: Optional[str] = None,
                 branch: Optional[str] = None,
                 subfolder: Optional[str] = None,
                 job_id: Optional[str] = None,
                 conflict_id: Optional[int] = None,
                 page_id: Optional[str] = None,
                 commit_sha: Optional[str] = None,
                 outcome: Optional[str] = None,
                 duration_ms: Optional[int] = None,
                 count_value: Optional[int] = None,
                 bytes_value: Optional[int] = None,
                 detail: Optional[dict] = None) -> None:
    """Append one server-observed event. Swallows every failure."""
    try:
        identity = _repo_dims_from_key(repo_key)
        if repo_key:
            identity["repo_key"] = repo_key
        if branch:
            identity["branch"] = branch
        if subfolder is not None:
            identity["subfolder"] = subfolder
        identity.update(_correlation_from_request(request))
        env = {
            "event_type": event_type,
            "domain": domain,
            "observed_by": "server_observed",
            "source": source,
            "identity": identity,
            "detail": detail or {},
        }
        # interaction correlation rides at the top level too (column).
        if "interaction_id" in identity:
            env["interaction_id"] = identity["interaction_id"]
        if job_id:
            env["job_id"] = job_id
        if conflict_id is not None:
            env["conflict_id"] = conflict_id
        if page_id:
            env["page_id"] = page_id
        if commit_sha:
            env["commit_sha"] = commit_sha
        if outcome:
            env["outcome"] = outcome
        if duration_ms is not None:
            env["duration_ms"] = duration_ms
        if count_value is not None:
            env["count_value"] = count_value
        if bytes_value is not None:
            env["bytes_value"] = bytes_value
        # Bounded: a contended analytics.db (busy_timeout 5s) must never
        # stall a delivery hot path — cap the await at 1s. The to_thread
        # write itself still completes in the background (best-effort
        # durability), only the caller stops waiting (codex cp3 #2).
        await asyncio.wait_for(_store().append_server_event(env), timeout=1.0)
    except asyncio.TimeoutError:
        logger.warning(f"analytics.record({event_type}) slow write — "
                       "detached (ignored)")
    except Exception as exc:
        logger.warning(f"analytics.record({event_type}) failed (ignored): {exc}")

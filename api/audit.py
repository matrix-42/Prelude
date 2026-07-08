"""Audit emit helper (see docs/AUDIT_LOG_DESIGN.md).

`record()` is the single chokepoint that every mutating endpoint / background
handler calls. It NEVER raises into the caller — an audit-write failure must not
fail the user's action. The store owns the `audit_log` table; this module owns
the policy: actor derivation, a defense-in-depth recursive redactor, and the
canonical action vocabulary.

No multi-user: actor is just a *source* — `api` (+ best-effort IP), `scheduler`
(cron-fired job), or `system` (lifespan). `via_token` records which credential a
caller *presented* (not validated here) so secret/diagnostic access is traceable.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)


class A:
    """Canonical audit action strings (avoid stringly-typing call sites)."""
    WIKI_GENERATE = "wiki.generate"
    WIKI_CACHE_DELETE = "wiki_cache.delete"
    GUIDANCE_SAVE = "guidance.save"
    GUIDANCE_REGENERATE = "guidance.regenerate"
    SECRET_STORE = "secret.store"
    SECRET_DELETE = "secret.delete"
    SCHEDULE_UPSERT = "schedule.upsert"
    SCHEDULE_DELETE = "schedule.delete"
    AUTO_CORRECTION_TOGGLE = "auto_correction.toggle"
    JOB_TRIGGER = "job.trigger"
    JOB_CANCEL = "job.cancel"
    JOB_RESUME = "job.resume"
    CONFLICT_REPORT = "conflict.report"
    FILTERS_SAVE = "filters.save"
    STALE_UPDATE_BASELINE = "stale_update.baseline_advanced"
    CONFLICT_RECONCILE_RUN = "conflict_reconcile.run"
    SYSTEM_STARTUP = "system.startup"
    SYSTEM_SHUTDOWN = "system.shutdown"
    FAQ_TOGGLE = "faq_toggle"
    FAQ_PIN = "faq_pin"
    FAQ_RUN_NOW = "faq_run_now"


# Keys whose values must never be persisted, matched case-insensitively at any
# depth. The store/strip-on-write paths already keep tokens out of params; this
# is defense-in-depth over whatever `detail` a caller hands us. (The shared
# `_scrub_params_for_response` is shallow + exact-key — insufficient here.)
_REDACT_RE = re.compile(
    r"(token|secret|password|passwd|authorization|api[_-]?key|access[_-]?key)",
    re.IGNORECASE,
)
_REDACTED = "***REDACTED***"


def redact(value: Any) -> Any:
    """Recursively drop sensitive values from a JSON-able structure."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(k, str) and _REDACT_RE.search(k):
                out[k] = _REDACTED
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def from_request(request) -> tuple[str, Optional[str], Optional[str]]:
    """Derive (actor_kind, actor, via_token) from a FastAPI Request.

    actor is best-effort: the first X-Forwarded-For hop if the trusted Next
    proxy set one, else the immediate peer (often loopback for browser traffic,
    the real IP for direct skill-client callers). via_token records which gate
    credential the caller presented (header presence, not validation).
    """
    actor: Optional[str] = None
    try:
        xff = request.headers.get("x-forwarded-for")
        if xff:
            actor = xff.split(",")[0].strip()
        elif request.client:
            actor = request.client.host
    except Exception:  # pragma: no cover - never let actor derivation fail
        actor = None
    via_token: Optional[str] = None
    try:
        if request.headers.get("x-prelude-conflict-token"):
            via_token = "conflict-token"
        elif request.headers.get("x-prelude-diag-token"):
            via_token = "diag-token"
    except Exception:  # pragma: no cover
        via_token = None
    return "api", actor, via_token


async def record(
    store, *, action: str, request=None, actor_kind: str = "system",
    actor: Optional[str] = None, via_token: Optional[str] = None,
    repo_key: Optional[str] = None, target: Optional[str] = None,
    outcome: str = "ok", detail: Optional[dict] = None,
    job_id: Optional[str] = None,
) -> None:
    """Persist one audit row. Never raises.

    Pass `request=` for an API action to auto-fill actor_kind/actor/via_token;
    omit it for scheduler/system actions (pass actor_kind explicitly).
    """
    try:
        if request is not None:
            actor_kind, actor, vt = from_request(request)
            if via_token is None:
                via_token = vt
        clean = redact(detail) if detail else None
        await store.record_audit(
            action=action, actor_kind=actor_kind, actor=actor,
            via_token=via_token, repo_key=repo_key, target=target,
            outcome=outcome, detail=clean, job_id=job_id,
        )
    except Exception:  # never break the caller's operation
        logger.exception("audit.record failed for action=%s", action)

"""Per-repo FAQ policy config + the per-wiki artifact lock.

Config (docs/FAQ_DESIGN.md §3.7): policy is NOT guidance — it lives in
`~/.prelude/faq_config/<type>__<owner>__<repo>.yaml` (repo-level, shared across
branches, same sanitize rules as wiki_guidance). Global defaults are the
FaqConfig dataclass; the YAML only overrides. The effective config is
snapshotted into faq_runs.config_json by the maintenance job.

Lock (§3.8): a per-wiki flock in a STABLE root OUTSIDE the wiki dir
(`~/.prelude/locks/<repo_key>.lock`) — force_rebuild deletes the wiki dir
itself, so a lockfile inside it could be unlinked while held (r2 #3).
Acquired by force_rebuild purges and by FAQ maintenance around a wiki's
publish step.
"""
from __future__ import annotations

import fcntl
import logging
import os
import re
from contextlib import contextmanager
from dataclasses import fields
from typing import Any, Dict

from api.faq_store import FaqConfig

logger = logging.getLogger(__name__)

_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9._-]")


def faq_config_path(repo_type: str, owner: str, repo: str) -> str:
    # Route through get_prelude_root() (not a hardcoded ~/.prelude) so the
    # per-repo FAQ config honours the configurable/isolated root — prod is
    # unchanged (root == ~/.prelude), tests get a per-test root instead of a
    # SHARED ~/.prelude/faq_config that races across xdist workers.
    from api.wiki_storage import get_prelude_root
    base = "__".join(_SANITIZE_RE.sub("_", x) for x in (repo_type, owner, repo))
    return os.path.join(get_prelude_root(), "faq_config", f"{base}.yaml")


# Keys the YAML may override (flat FaqConfig field names plus the two lists).
_OVERRIDABLE = {f.name for f in fields(FaqConfig)}


def load_faq_config(repo_type: str, owner: str, repo: str) -> FaqConfig:
    """Global defaults + per-repo YAML overrides. Unknown keys are logged and
    ignored; a broken file falls back to defaults (fail-open on POLICY — the
    correctness gates never live here)."""
    cfg = FaqConfig()
    path = faq_config_path(repo_type, owner, repo)
    if not os.path.isfile(path):
        return cfg
    try:
        import yaml
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f.read(32 * 1024)) or {}
        overrides: Dict[str, Any] = data.get("faq", data) or {}
        # Validate into a staging dict FIRST (S5R #8): type-checked against
        # the dataclass defaults, applied all-or-nothing — a broken file can
        # never yield a partially-mutated or type-confused config.
        staged: Dict[str, Any] = {}
        defaults = FaqConfig()
        for k, v in overrides.items():
            if k not in _OVERRIDABLE:
                logger.warning("faq_config %s: unknown key %r ignored", path, k)
                continue
            want = type(getattr(defaults, k))
            if want is bool:
                if not isinstance(v, bool):     # YAML "false" is a truthy str
                    raise ValueError(f"{k}: expected bool, got {type(v).__name__}")
            elif want in (int, float):
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    raise ValueError(f"{k}: expected number, got {type(v).__name__}")
                v = want(v)
            elif not isinstance(v, want):
                raise ValueError(f"{k}: expected {want.__name__}, "
                                 f"got {type(v).__name__}")
            staged[k] = v
        for k, v in staged.items():
            setattr(cfg, k, v)
    except Exception as e:  # noqa: BLE001 — policy is fail-open TO DEFAULTS
        logger.warning("faq_config %s invalid (%s) — using defaults", path, e)
        return FaqConfig()
    return cfg


class async_wiki_artifact_lock:
    """Async variant: acquires the flock in a WORKER THREAD so a contended
    lock parks a thread, never the event loop (HR #7)."""

    def __init__(self, repo_key: str):
        self._repo_key = repo_key
        self._cm = None

    async def __aenter__(self):
        import asyncio
        self._cm = wiki_artifact_lock(self._repo_key)
        await asyncio.to_thread(self._cm.__enter__)
        return self

    async def __aexit__(self, *exc):
        import asyncio
        await asyncio.to_thread(self._cm.__exit__, *exc)
        return False


@contextmanager
def wiki_artifact_lock(repo_key: str, timeout_note: str = ""):
    """Blocking per-wiki flock in the stable lock root (§3.8). The lock file
    is never deleted (tiny, reused), so the inode cannot be swapped out from
    under a holder."""
    from api.wiki_storage import get_prelude_root
    root = os.path.join(get_prelude_root(), "locks")
    os.makedirs(root, exist_ok=True)
    path = os.path.join(root, f"{_SANITIZE_RE.sub('_', repo_key)}.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

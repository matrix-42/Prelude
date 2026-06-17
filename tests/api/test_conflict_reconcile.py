"""Tests for the Phase-2 conflict-reconcile machinery.

Three layers, all in one file:

1. Store methods on `api.job_store.JobStore`:
   - `ensure_schedule_exists` — INSERT-OR-IGNORE seed that never flips an
     existing row's enabled/cron/params (operator's value survives).
   - `resolve_conflict` — terminal transition that stores status + resolution,
     clears the reconcile lease, sets last_processed_at, and writes a
     `status_change` event.

2. The repo-less handler `api.jobs.conflict_reconcile.handle_conflict_reconcile`:
   Phase-2 deterministic rule — a pending conflict whose page is gone is
   `dismissed_invalid`; an existing page stays pending; one bad conflict must
   not fail the whole job.

3. The HTTP + scheduler wiring:
   - `GET/PUT /api/settings/auto-correction` (the sentinel schedule's enabled,
     disable-not-delete).
   - The scheduler fires the sentinel CONFLICT_RECONCILE schedule without the
     STALE_UPDATE 5-part guard and without param enrichment.
   - `GET /api/schedules` excludes the sentinel CONFLICT_RECONCILE row.

Mirrors the style of `test_conflict_store.py`, `test_conflict_api.py`, and
`test_job_scheduler.py`. No real LLM, no real network.
"""
from __future__ import annotations

import json
import sqlite3

import pytest
from zoneinfo import ZoneInfo

from api.conflict_model import ConflictStatus, WikiConflict
from api.job_model import (
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_scheduler import JobScheduler
from api.job_store import (
    DEFAULT_CONFLICT_CRON,
    SENTINEL_CONFLICT_REPO_KEY,
    JobStore,
)


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", branch="main")
REPO2 = make_repo_key("local", "bob", "another", "en", branch="main")
PAGE = "architecture/overview"
PROVIDER = "claude-code-subscription"


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Direct-sqlite helpers (mirrors test_conflict_store.py).
# ---------------------------------------------------------------------------

def _raw(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _events(db_path, conflict_id):
    conn = _raw(db_path)
    try:
        return conn.execute(
            "SELECT kind, payload FROM wiki_conflict_events "
            "WHERE conflict_id=? ORDER BY id",
            (conflict_id,),
        ).fetchall()
    finally:
        conn.close()


def _lease_row(db_path, conflict_id):
    conn = _raw(db_path)
    try:
        return conn.execute(
            "SELECT processing_job_id, processing_started_at, "
            "last_processed_at, status, resolution "
            "FROM wiki_conflicts WHERE id=?",
            (conflict_id,),
        ).fetchone()
    finally:
        conn.close()


def _set_lease(db_path, conflict_id, job_id="job-x"):
    """Pretend a reconcile lease is held, so resolve_conflict has something
    to clear."""
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE wiki_conflicts SET processing_job_id=?, "
            "processing_started_at=? WHERE id=?",
            (job_id, now_aware().isoformat(), conflict_id),
        )
        conn.commit()
    finally:
        conn.close()


async def _make_pending(store, *, repo=REPO, page=PAGE, claim="claim",
                        ref="ref") -> WikiConflict:
    c, _ = await store.report_conflict(
        repo_key=repo, page_id=page, wiki_claim=claim, source_ref=ref,
    )
    return c


# ===========================================================================
# 1. ensure_schedule_exists — seed, never flip an existing row
# ===========================================================================

async def test_ensure_creates_enabled_true(store):
    s = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, enabled=True,
    )
    assert s.id > 0
    assert s.job_type == JobType.CONFLICT_RECONCILE
    assert s.repo_key == SENTINEL_CONFLICT_REPO_KEY
    assert s.cron == DEFAULT_CONFLICT_CRON
    assert bool(s.enabled) is True


async def test_ensure_idempotent_returns_existing_row(store):
    a = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, enabled=True,
    )
    b = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron="0 0 * * *", enabled=False,
    )
    assert b.id == a.id
    # Exactly one row for this (job_type, repo_key).
    assert len(await store.list_schedules()) == 1


async def test_ensure_does_not_flip_enabled_off(store):
    """A startup seed that re-calls with enabled=False must NOT disable the
    operator's enabled row."""
    await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, enabled=True,
    )
    again = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron="9 9 * * *", enabled=False,
    )
    assert bool(again.enabled) is True          # operator's True survives
    assert again.cron == DEFAULT_CONFLICT_CRON   # original cron survives


async def test_ensure_does_not_flip_enabled_on(store):
    """The mirror case: a disabled row must survive a re-seed with
    enabled=True (operator turned it off, seed must not turn it back on)."""
    await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, enabled=False,
    )
    again = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, enabled=True,
    )
    assert bool(again.enabled) is False


async def test_ensure_does_not_overwrite_params(store):
    await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, params={"keep": "me"}, enabled=True,
    )
    again = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, params={"overwrite": "no"}, enabled=True,
    )
    params = json.loads(again.params) if isinstance(again.params, str) \
        else (again.params or {})
    assert params == {"keep": "me"}


# ===========================================================================
# 2. resolve_conflict
# ===========================================================================

async def test_resolve_terminal_stores_status_and_resolution(store, db_path):
    c = await _make_pending(store)
    _set_lease(db_path, c.id)

    out = await store.resolve_conflict(
        c.id, status=ConflictStatus.DISMISSED_INVALID,
        resolution={"action": "dismissed_invalid", "reason": "page gone"},
        job_id="job-1",
    )
    assert out is not None
    assert out.id == c.id
    assert out.status == ConflictStatus.DISMISSED_INVALID
    assert out.last_processed_at is not None
    # Resolution stored as JSON.
    res = json.loads(out.resolution)
    assert res["action"] == "dismissed_invalid"
    assert res["reason"] == "page gone"


async def test_resolve_clears_the_lease(store, db_path):
    c = await _make_pending(store)
    _set_lease(db_path, c.id, job_id="leaser")
    # Sanity: lease is set first.
    pre = _lease_row(db_path, c.id)
    assert pre["processing_job_id"] == "leaser"

    await store.resolve_conflict(
        c.id, status=ConflictStatus.RESOLVED_FIXED, job_id="job-1",
    )
    post = _lease_row(db_path, c.id)
    assert post["processing_job_id"] is None
    assert post["processing_started_at"] is None
    assert post["last_processed_at"] is not None


async def test_resolve_emits_status_change_event(store, db_path):
    c = await _make_pending(store)
    # report_conflict already wrote a "received" event; resolve appends one.
    await store.resolve_conflict(
        c.id, status=ConflictStatus.DISMISSED_INVALID, job_id="job-7",
    )
    evs = _events(db_path, c.id)
    kinds = [e["kind"] for e in evs]
    assert "status_change" in kinds
    sc = next(e for e in evs if e["kind"] == "status_change")
    payload = json.loads(sc["payload"])
    assert payload["from"] == ConflictStatus.PENDING.value
    assert payload["to"] == ConflictStatus.DISMISSED_INVALID.value
    assert payload["job_id"] == "job-7"


async def test_resolve_unknown_id_returns_none(store):
    assert await store.resolve_conflict(
        999999, status=ConflictStatus.DISMISSED_INVALID,
    ) is None


async def test_resolve_accepts_conflict_status_enum(store):
    c = await _make_pending(store)
    out = await store.resolve_conflict(
        c.id, status=ConflictStatus.RESOLVED_FIXED,
    )
    assert out.status == ConflictStatus.RESOLVED_FIXED


async def test_resolve_accepts_raw_string_status(store):
    c = await _make_pending(store)
    out = await store.resolve_conflict(
        c.id, status=ConflictStatus.DISMISSED_INVALID.value,  # raw str
    )
    assert out.status == ConflictStatus.DISMISSED_INVALID


async def test_resolve_stores_last_checked_page_hash(store):
    c = await _make_pending(store)
    out = await store.resolve_conflict(
        c.id, status=ConflictStatus.RESOLVED_FIXED,
        last_checked_page_hash="hash-abc",
    )
    assert out.last_checked_page_hash == "hash-abc"


# ===========================================================================
# 3 + 4. handle_conflict_reconcile — deterministic verdict + resilience
# ===========================================================================

async def _make_reconcile_job(store):
    return await store.create_job(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        trigger=TriggerType.SCHEDULED, priority=Priority.NORMAL,
        provider=PROVIDER, params={},
    )


async def test_handler_dismisses_missing_page(store, monkeypatch):
    import api.jobs.conflict_reconcile as cr

    c = await _make_pending(store)
    monkeypatch.setattr(cr.wiki_storage, "branch_for_key", lambda key: "main")
    monkeypatch.setattr(
        cr.wiki_storage, "read_page",
        lambda *a, **kw: None,  # page gone
    )

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    updated = await store.get_conflict(c.id)
    assert updated.status == ConflictStatus.DISMISSED_INVALID
    res = json.loads(updated.resolution)
    assert res["action"] == ConflictStatus.DISMISSED_INVALID.value
    assert res["phase"] == "deterministic"


# NOTE: the Phase-2 "deterministic-only" handler tests that asserted an
# existing page stays pending were superseded when the handler gained the
# Phase-5 source+LLM verification pass (an existing page now goes to the
# verifier, it does not just stay pending). The current handler's behaviour
# — no_discrepancy / fix / dismiss, per-conflict containment, leases, caps,
# atomic write — is covered comprehensively in test_conflict_reconcile_llm.py.
# The still-valid deterministic case (missing page -> dismissed_invalid) is
# kept above in test_handler_dismisses_missing_page.


async def test_handler_seeds_resume_context(store, monkeypatch):
    import api.jobs.conflict_reconcile as cr

    await _make_pending(store)
    monkeypatch.setattr(cr.wiki_storage, "branch_for_key", lambda key: "main")
    monkeypatch.setattr(cr.wiki_storage, "read_page", lambda *a, **kw: "# x")

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    refreshed = await store.get_job(job.job_id)
    assert refreshed.resume_context is not None


async def test_handler_empty_pending_completes(store, monkeypatch):
    """No pending conflicts -> the job still drives progress to done."""
    import api.jobs.conflict_reconcile as cr

    monkeypatch.setattr(cr.wiki_storage, "branch_for_key", lambda key: "main")
    monkeypatch.setattr(cr.wiki_storage, "read_page", lambda *a, **kw: None)

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    refreshed = await store.get_job(job.job_id)
    assert refreshed.progress_obj().steps_done == 1


# ===========================================================================
# 5. Settings endpoints — GET/PUT /api/settings/auto-correction
# ===========================================================================

async def test_settings_get_absent_is_disabled(client):
    r = await client.get("/api/settings/auto-correction")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["enabled"] is False
    assert data["schedule_id"] is None


async def test_settings_put_true_creates_and_enables(client):
    r = await client.put("/api/settings/auto-correction",
                         json={"enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is True

    g = await client.get("/api/settings/auto-correction")
    gj = g.json()
    assert gj["enabled"] is True
    assert isinstance(gj["schedule_id"], int)


async def test_settings_put_false_is_disable_not_delete(client):
    # Enable first.
    await client.put("/api/settings/auto-correction", json={"enabled": True})
    enabled = (await client.get("/api/settings/auto-correction")).json()
    sched_id = enabled["schedule_id"]

    # Disable.
    r = await client.put("/api/settings/auto-correction",
                         json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False

    # Row still exists (same id), just disabled.
    g = (await client.get("/api/settings/auto-correction")).json()
    assert g["enabled"] is False
    assert g["schedule_id"] == sched_id


# ===========================================================================
# 6. Scheduler fires the sentinel schedule
# ===========================================================================

async def test_scheduler_fires_sentinel_conflict_reconcile(store):
    """The sentinel-keyed CONFLICT_RECONCILE schedule must fire: it is NOT
    rejected by the STALE_UPDATE 5-part branchless guard, and it is NOT
    param-enriched (it's repo-less)."""
    scheduler = JobScheduler(store, tz=ZoneInfo("UTC"))

    sched = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron="* * * * *", enabled=True,
    )
    from datetime import timedelta
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2),
    )

    await scheduler._fire_cron_schedules()

    jobs = await store.get_active_jobs(
        JobType.CONFLICT_RECONCILE, SENTINEL_CONFLICT_REPO_KEY)
    assert len(jobs) == 1
    assert jobs[0].trigger == TriggerType.SCHEDULED
    assert jobs[0].repo_key == SENTINEL_CONFLICT_REPO_KEY


async def test_scheduler_disabled_sentinel_does_not_fire(store):
    scheduler = JobScheduler(store, tz=ZoneInfo("UTC"))
    sched = await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron="* * * * *", enabled=False,
    )
    from datetime import timedelta
    await store.mark_schedule_fired(
        sched.id, fired_at=now_aware() - timedelta(minutes=2),
    )

    await scheduler._fire_cron_schedules()
    jobs = await store.get_active_jobs(
        JobType.CONFLICT_RECONCILE, SENTINEL_CONFLICT_REPO_KEY)
    assert jobs == []


# ===========================================================================
# 7. GET /api/schedules excludes the sentinel CONFLICT_RECONCILE schedule
# ===========================================================================

async def test_schedules_list_excludes_conflict_reconcile(client):
    from api.api import _get_store
    store = _get_store()
    # Seed the sentinel CONFLICT_RECONCILE schedule + a normal GENERATE_WIKI one.
    await store.ensure_schedule_exists(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        cron=DEFAULT_CONFLICT_CRON, enabled=True,
    )
    await store.upsert_schedule(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO,
        cron="0 2 * * *",
        params={"owner": "alice", "repo": "myrepo", "repo_type": "local",
                "language": "en", "provider": PROVIDER},
        enabled=True,
    )

    r = await client.get("/api/schedules")
    assert r.status_code == 200, r.text
    rows = r.json()
    job_types = {row["job_type"] for row in rows}
    assert "CONFLICT_RECONCILE" not in job_types
    assert "GENERATE_WIKI" in job_types
    # Only the normal one is returned.
    assert len(rows) == 1
    assert rows[0]["repo_key"] == REPO

"""Retention prune — age + row-cap, FK-safe, terminal-only (§3.4)."""
from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from api.job_model import (
    JobStatus, JobType, Priority, TriggerType, make_repo_key, now_aware,
)
from api.job_store import JobStore

pytestmark = pytest.mark.integration


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


def _old_iso(days: int) -> str:
    return (now_aware() - timedelta(days=days)).isoformat()


async def test_audit_age_prune(store, db_path, monkeypatch):
    monkeypatch.setenv("PRELUDE_AUDIT_RETENTION_DAYS", "30")
    await store.record_audit(action="fresh", actor_kind="system")
    await store.record_audit(action="old", actor_kind="system")
    with sqlite3.connect(str(db_path)) as c:
        c.execute("UPDATE audit_log SET ts=? WHERE action='old'", (_old_iso(100),))
    counts = await store.prune_old_rows()
    rows = await store.list_audit()
    assert {r["action"] for r in rows} == {"fresh"}
    assert counts["audit_log"] == 1


async def test_audit_row_cap(store, monkeypatch):
    monkeypatch.setenv("PRELUDE_AUDIT_RETENTION_DAYS", "3650")  # age never trips
    monkeypatch.setenv("PRELUDE_AUDIT_MAX_ROWS", "5")
    for i in range(8):
        await store.record_audit(action=f"a{i}", actor_kind="system")
    await store.prune_old_rows()
    rows = await store.list_audit(limit=100)
    assert len(rows) == 5
    # Newest kept: a7..a3 (the 5 most recent).
    assert {r["action"] for r in rows} == {f"a{i}" for i in range(3, 8)}


async def test_jobs_prune_terminal_only_and_fk_safe(store, db_path, monkeypatch):
    monkeypatch.setenv("PRELUDE_JOB_RETENTION_DAYS", "30")
    monkeypatch.setenv("PRELUDE_EVENT_RETENTION_DAYS", "30")

    # Old terminal job (+ its transition events).
    j1 = await store.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("github", "o", "r1", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription", params={})
    await store.transition(j1.job_id, JobStatus.RUNNING)
    await store.transition(j1.job_id, JobStatus.COMPLETED)

    # Live (non-terminal) job — must survive even if old.
    j2 = await store.create_job(
        job_type=JobType.GENERATE_WIKI,
        repo_key=make_repo_key("github", "o", "r2", "en", "main"),
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription", params={})

    old = _old_iso(100)
    with sqlite3.connect(str(db_path)) as c:
        c.execute("UPDATE jobs SET completed_at=? WHERE job_id=?", (old, j1.job_id))
        c.execute("UPDATE job_events SET ts=? WHERE job_id=?", (old, j1.job_id))
        c.execute("UPDATE jobs SET created_at=? WHERE job_id=?", (old, j2.job_id))

    counts = await store.prune_old_rows()

    remaining = {j.job_id for j in await store.list_jobs(limit=100)}
    assert j1.job_id not in remaining          # old terminal pruned
    assert j2.job_id in remaining              # non-terminal kept
    assert counts["jobs"] >= 1
    # FK-safe: j1's events were deleted before the job; no orphan/exception.
    with sqlite3.connect(str(db_path)) as c:
        left = c.execute("SELECT COUNT(*) FROM job_events WHERE job_id=?",
                         (j1.job_id,)).fetchone()[0]
    assert left == 0


async def test_prune_is_idempotent_when_nothing_old(store):
    await store.record_audit(action="keep", actor_kind="system")
    counts = await store.prune_old_rows()
    assert counts == {"audit_log": 0, "wiki_conflict_events": 0,
                      "job_events": 0, "jobs": 0, "wiki_conflicts": 0}
    assert len(await store.list_audit()) == 1


async def test_prune_terminal_wiki_conflicts_age_and_cap(store, monkeypatch):
    """P1 growth audit: wiki_conflicts parent rows were the one unbounded
    table. Terminal (resolved_*/dismissed_*) rows past retention are pruned
    WITH their child events; open rows (pending/processing/deferred) are
    kept forever regardless of age."""
    import sqlite3 as _sq
    from datetime import timedelta
    from api.job_model import now_aware
    old = (now_aware() - timedelta(days=400)).isoformat()
    conn = _sq.connect(store._db_path)
    for i, status in enumerate(("resolved_fixed", "dismissed_false_alarm",
                                "pending", "deferred")):
        conn.execute(
            "INSERT INTO wiki_conflicts (repo_key, page_id, fingerprint,"
            " status, wiki_claim, created_at, updated_at, first_seen_at,"
            " last_seen_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"rk{i}", f"p{i}", f"h{i}", status, "claim", old, old, old, old))
        cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO wiki_conflict_events (conflict_id, ts, kind,"
            " payload) VALUES (?, ?, 'status_change', '{}')", (cid, old))
    conn.commit(); conn.close()
    counts = await store.prune_old_rows()
    assert counts["wiki_conflicts"] == 2          # the two terminal rows
    conn = _sq.connect(store._db_path)
    left = {r[0] for r in conn.execute(
        "SELECT status FROM wiki_conflicts").fetchall()}
    orphan_events = conn.execute(
        "SELECT COUNT(*) FROM wiki_conflict_events e WHERE NOT EXISTS "
        "(SELECT 1 FROM wiki_conflicts c WHERE c.id = e.conflict_id)"
    ).fetchone()[0]
    conn.close()
    assert left == {"pending", "deferred"}        # open rows survive any age
    assert orphan_events == 0                     # children went with parents

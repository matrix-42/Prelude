"""Fire-time guard: the scheduler must REFUSE to fire a branchless 4-part
STALE_UPDATE schedule.

Context: branch-as-identity (Phase 4) keys schedules as 5-part
`type__owner__repo__b-<hash>__lang`. A legacy 4-part STALE_UPDATE schedule has
no resolvable branch; firing it would run a STALE_UPDATE with no expected
branch and bypass the drift guard in `api/jobs/stale_update.py`.

The old startup repo-key migration (which disabled such rows at boot) has been
removed — legacy 4-part data is purged and new data is always 5-part. This
fire-time guard in `job_scheduler._fire_cron_schedules` is now the sole, and
sufficient, safety net: even if a 4-part row appears (e.g. a stale client
path), the scheduler refuses to fire it. This test pins that behavior.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from api.job_store import JobStore


pytestmark = pytest.mark.api


def _insert_schedule(
    db_path: str, *, sched_id: int, job_type: str, repo_key: str,
    params: dict, enabled: int = 1,
) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO job_schedules "
            "(id, job_type, repo_key, cron, enabled, params) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sched_id, job_type, repo_key, "0 2 * * *", enabled,
             json.dumps(params)),
        )


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Fresh JobStore at a tmp path."""
    db_path = tmp_path / "jobs.db"
    monkeypatch.setenv("PRELUDE_DB_PATH", str(db_path))
    store = JobStore()
    return store, str(db_path)


async def test_scheduler_refuses_branchless_at_fire_time(db, monkeypatch):
    """Even if a 4-part STALE_UPDATE schedule is enabled in the DB, the
    scheduler must REFUSE to fire it (no create_job call)."""
    from api.job_scheduler import JobScheduler

    store, path = db
    _insert_schedule(
        path, sched_id=50, job_type="STALE_UPDATE",
        repo_key="local__alice__myrepo__en",
        params={"branch": "main"},  # has branch, but the key is 4-part
        enabled=1,
    )
    scheduler = JobScheduler(store)

    created = []
    real_create_job = store.create_job

    async def spy_create(**kwargs):
        created.append(kwargs)
        return await real_create_job(**kwargs)

    monkeypatch.setattr(store, "create_job", spy_create)
    await scheduler._fire_cron_schedules()
    assert not created, (
        f"Scheduler fired a branchless STALE_UPDATE; created={created!r}"
    )

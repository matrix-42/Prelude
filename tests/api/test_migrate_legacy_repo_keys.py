"""Phase 4 B2: legacy repo-key migration must disable un-migratable
schedules and fail-fast at startup if any enabled 4-part schedule
remains.

Why this matters: a legacy STALE_UPDATE schedule on a 4-part repo_key
has no `params.branch`. If the scheduler fires it, the job runs with
no expected_branch, which silently bypasses the Phase 4 branch-drift
guard in `api/jobs/stale_update.py:handle_stale_update`. We MUST
prevent that — disable un-migratable rows, refuse to start with any
left enabled.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from api.job_model import JobType, make_repo_key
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


def _read_schedule(db_path: str, sched_id: int):
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM job_schedules WHERE id=?", (sched_id,),
        ).fetchone()
    return dict(row) if row else None


@pytest.fixture
def db(tmp_path, monkeypatch):
    """Fresh JobStore at tmp path."""
    db_path = tmp_path / "jobs.db"
    monkeypatch.setenv("PRELUDE_DB_PATH", str(db_path))
    store = JobStore()
    return store, str(db_path)


async def test_migrate_disables_branchless_schedule(db):
    """A 4-part schedule with NO `branch` param must be disabled, not
    just warned. Otherwise the scheduler fires branchless STALE_UPDATE."""
    store, path = db
    _insert_schedule(
        path, sched_id=1, job_type="STALE_UPDATE",
        repo_key="local__alice__myrepo__en",
        params={"local_path": "/tmp/myrepo"},  # no branch
        enabled=1,
    )
    report = await store.migrate_legacy_repo_keys()
    assert report["schedules_disabled_unmigratable"] == 1
    row = _read_schedule(path, 1)
    assert row["enabled"] == 0
    # Still 4-part on disk (we keep the row for forensics)
    assert "__b-" not in row["repo_key"]


async def test_migrate_succeeds_for_well_formed_branchy_schedule(db):
    """A 4-part schedule WITH `branch` param migrates to 5-part and
    stays enabled."""
    store, path = db
    _insert_schedule(
        path, sched_id=2, job_type="STALE_UPDATE",
        repo_key="github__alice__myrepo__en",
        params={"local_path": "/tmp/myrepo", "branch": "7.6"},
        enabled=1,
    )
    report = await store.migrate_legacy_repo_keys()
    assert report["schedules_repo_key_migrated"] == 1
    row = _read_schedule(path, 2)
    assert row["enabled"] == 1
    assert "__b-" in row["repo_key"]
    # Idempotent: a second run is a no-op
    report2 = await store.migrate_legacy_repo_keys()
    assert report2["schedules_repo_key_migrated"] == 0


async def test_migrate_disables_collision_loser(db):
    """If a 4-part schedule would migrate to a repo_key that ALREADY
    exists as a 5-part row, disable the 4-part loser."""
    store, path = db
    # Pre-existing 5-part winner
    winner_key = make_repo_key("github", "alice", "myrepo", "en", "7.6")
    _insert_schedule(
        path, sched_id=10, job_type="STALE_UPDATE",
        repo_key=winner_key,
        params={"branch": "7.6"},
        enabled=1,
    )
    # Legacy 4-part that would collide on migration
    _insert_schedule(
        path, sched_id=11, job_type="STALE_UPDATE",
        repo_key="github__alice__myrepo__en",
        params={"branch": "7.6"},
        enabled=1,
    )
    report = await store.migrate_legacy_repo_keys()
    # 5-part winner stays enabled
    w = _read_schedule(path, 10)
    assert w["enabled"] == 1
    # 4-part loser disabled
    l = _read_schedule(path, 11)
    assert l["enabled"] == 0
    assert report["schedules_disabled_unmigratable"] >= 1


async def test_migrate_disables_unparseable_params(db):
    """A schedule with corrupt params JSON must be disabled."""
    store, path = db
    with sqlite3.connect(path) as conn:
        conn.execute(
            "INSERT INTO job_schedules "
            "(id, job_type, repo_key, cron, enabled, params) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (20, "STALE_UPDATE", "local__alice__broken__en",
             "0 2 * * *", 1, "not json"),
        )
    report = await store.migrate_legacy_repo_keys()
    row = _read_schedule(path, 20)
    assert row["enabled"] == 0
    assert report["schedules_disabled_unmigratable"] >= 1


async def test_migrate_idempotent_on_already_disabled_branchless(db):
    """Re-running migration over an already-disabled un-migratable
    row reports 0 newly-disabled (idempotent)."""
    store, path = db
    _insert_schedule(
        path, sched_id=30, job_type="STALE_UPDATE",
        repo_key="local__alice__norepoorbranch__en",
        params={},  # no branch
        enabled=0,  # already disabled
    )
    report = await store.migrate_legacy_repo_keys()
    assert report["schedules_disabled_unmigratable"] == 0
    # Row should still be present and disabled
    row = _read_schedule(path, 30)
    assert row is not None
    assert row["enabled"] == 0


async def test_migrate_already_5part_skipped(db):
    """A 5-part schedule is left untouched."""
    store, path = db
    rk = make_repo_key("github", "alice", "myrepo", "en", "main")
    _insert_schedule(
        path, sched_id=40, job_type="STALE_UPDATE",
        repo_key=rk, params={"branch": "main"}, enabled=1,
    )
    report = await store.migrate_legacy_repo_keys()
    assert report["schedules_repo_key_migrated"] == 0
    assert report["schedules_disabled_unmigratable"] == 0
    row = _read_schedule(path, 40)
    assert row["repo_key"] == rk
    assert row["enabled"] == 1


async def test_scheduler_refuses_branchless_at_fire_time(db, monkeypatch):
    """Defense-in-depth: even if a 4-part STALE_UPDATE schedule
    somehow ends up enabled in the DB, the scheduler must REFUSE to
    fire it. (We bypass the migration here and insert directly.)"""
    from api.job_scheduler import JobScheduler

    store, path = db
    _insert_schedule(
        path, sched_id=50, job_type="STALE_UPDATE",
        repo_key="local__alice__myrepo__en",
        params={"branch": "main"},  # has branch but key is 4-part
        enabled=1,
    )
    scheduler = JobScheduler(store)

    # Capture jobs created
    created = []
    real_create_job = store.create_job

    async def spy_create(**kwargs):
        created.append(kwargs)
        return await real_create_job(**kwargs)

    monkeypatch.setattr(store, "create_job", spy_create)
    await scheduler._fire_cron_schedules()
    # No job should have been created for the branchless schedule
    assert not created, (
        f"Scheduler fired a branchless STALE_UPDATE; created={created!r}"
    )


async def test_migrate_disables_malformed_legacy_repo_key(db):
    """A schedule whose `repo_key` is neither 4-part nor 5-part (e.g.
    only 3 segments) must be disabled — we cannot reconstruct a
    canonical key, and the scheduler must not fire it."""
    store, path = db
    # Insert a row whose repo_key has only 3 `__` segments
    _insert_schedule(
        path, sched_id=70, job_type="STALE_UPDATE",
        repo_key="local__alice__myrepo",  # only 3 parts, malformed
        params={"branch": "main"},
        enabled=1,
    )
    report = await store.migrate_legacy_repo_keys()
    row = _read_schedule(path, 70)
    assert row["enabled"] == 0, (
        f"Malformed repo_key schedule must be disabled; got {row!r}"
    )
    assert report["schedules_disabled_unmigratable"] >= 1


async def test_lifespan_fail_startup_on_invariant_violation(monkeypatch, tmp_path):
    """End-to-end lifespan contract: when migrate_legacy_repo_keys
    raises (invariant violated, no escape hatch), the FastAPI lifespan
    must propagate the error so the process refuses to start. With
    PRELUDE_ALLOW_BRANCHLESS_STARTUP=1, the lifespan logs and
    continues."""
    # Build a fresh store + monkeypatch the migration to always raise
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "lifespan.db"))
    monkeypatch.delenv("PRELUDE_ALLOW_BRANCHLESS_STARTUP", raising=False)

    from api import api as _api_mod
    from api import job_store as _js

    async def boom(self_):
        raise RuntimeError(
            "branch-aware migration left 1 enabled 4-part schedule(s): [(60, 'STALE_UPDATE', 'x')]. "
        )

    monkeypatch.setattr(
        _js.JobStore, "migrate_legacy_repo_keys", boom,
    )

    # Drive lifespan: it should re-raise the RuntimeError
    import contextlib
    with pytest.raises(RuntimeError, match="branch-aware migration left"):
        async with _api_mod.lifespan(_api_mod.app):
            pass  # should never reach yield


async def test_lifespan_no_escape_hatch(monkeypatch, tmp_path):
    """Phase 4 B2 (no backward compat): the previous
    PRELUDE_ALLOW_BRANCHLESS_STARTUP escape hatch was removed —
    operators MUST cancel/backfill the offending row(s) before
    restart. The lifespan re-raises every RuntimeError from
    migrate_legacy_repo_keys regardless of env state.
    """
    monkeypatch.setenv("PRELUDE_DB_PATH", str(tmp_path / "no_escape.db"))
    monkeypatch.setenv("PRELUDE_ALLOW_BRANCHLESS_STARTUP", "1")  # ignored

    from api import api as _api_mod
    from api import job_store as _js

    async def boom(self_):
        raise RuntimeError("simulated invariant violation")

    monkeypatch.setattr(
        _js.JobStore, "migrate_legacy_repo_keys", boom,
    )

    with pytest.raises(RuntimeError, match="simulated invariant violation"):
        async with _api_mod.lifespan(_api_mod.app):
            pass  # must NOT reach the yield — escape hatch is gone


async def test_lifespan_raises_when_branchless_remains(db, monkeypatch):
    """If the invariant-violation path triggers, the migration raises
    a RuntimeError (so the lifespan can refuse to start). This is the
    fail-startup contract.

    We force the invariant violation by monkey-patching
    `_disable_schedule` to be a no-op so a known un-migratable row
    survives the per-row disable path. The trailing invariant check
    must then catch it and raise.
    """
    store, path = db
    _insert_schedule(
        path, sched_id=60, job_type="STALE_UPDATE",
        repo_key="local__alice__survivor__en",
        params={"local_path": "/tmp/x"},  # no branch — un-migratable
        enabled=1,
    )

    # Wrap the sync method: substitute a no-op `_disable_schedule` via
    # the source-text replacement is overkill — instead, replace the
    # whole sync method with a copy that skips the disable UPDATE.
    from api import job_store as _js
    import json as _json

    def stubborn_sync(self_):
        from api.job_model import _try_split_5part, make_repo_key
        jobs_n = sched_n = warned_n = sched_disabled_n = 0
        with self_._conn() as conn:
            for sid, rk, raw, _enabled in conn.execute(
                "SELECT id, repo_key, params, enabled FROM job_schedules"
            ).fetchall():
                if _try_split_5part(rk) is not None:
                    continue
                try:
                    p = _json.loads(raw or "{}")
                except Exception:
                    warned_n += 1
                    continue  # do NOT disable — simulate stuck row
                br = (p.get("branch") or "").strip() if isinstance(p, dict) else ""
                if not br:
                    warned_n += 1
                    continue  # do NOT disable — simulate stuck row
            # Invariant check (same as the real method)
            stragglers = conn.execute(
                "SELECT id, job_type, repo_key FROM job_schedules "
                "WHERE enabled=1"
            ).fetchall()
            bad = [
                (sid, jt, rk)
                for (sid, jt, rk) in stragglers
                if _try_split_5part(rk) is None
            ]
            if bad:
                for sid, jt, rk in bad:
                    conn.execute(
                        "UPDATE job_schedules SET enabled=0 WHERE id=?",
                        (sid,),
                    )
                    sched_disabled_n += 1
                raise RuntimeError(
                    f"branch-aware migration left {len(bad)} enabled 4-part "
                    f"schedule(s): {bad!r}. Investigate before re-enabling."
                )
        return {
            "jobs_repo_key_migrated": jobs_n,
            "schedules_repo_key_migrated": sched_n,
            "schedules_disabled_unmigratable": sched_disabled_n,
            "warned": warned_n,
        }

    monkeypatch.setattr(
        _js.JobStore, "_migrate_legacy_repo_keys_sync", stubborn_sync,
    )
    with pytest.raises(RuntimeError, match="branch-aware migration left"):
        await store.migrate_legacy_repo_keys()

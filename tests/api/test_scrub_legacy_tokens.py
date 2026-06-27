"""`JobStore.scrub_legacy_tokens()` — one-shot cleanup of any pre-Phase-2
plaintext tokens that might still live in `jobs.params` or
`job_schedules.params`.

Contract:
- Strips `token`, `access_token`, `password`, `secret` keys from the JSON.
- Preserves all other params.
- Idempotent — calling twice is safe and second call is a no-op (counts=0).
- Returns `{jobs_scrubbed, schedules_scrubbed}`.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from api.job_model import (
    JobType, JobStatus, Priority, TriggerType, make_repo_key,
)
from api.job_store import JobStore


pytestmark = pytest.mark.api


REPO_KEY = make_repo_key("local", "alice", "myrepo", "en", "main")


def _insert_legacy_job(db_path: str, *, job_id: str, params: dict) -> None:
    """Insert a row directly with raw `params` JSON — simulates a row from
    pre-Phase-2 code that wrote the token into jobs.params verbatim."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, job_type, repo_key, params_hash, trigger, priority,
                status, provider, params, progress, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id, JobType.GENERATE_WIKI.value, REPO_KEY, "phash",
                TriggerType.MANUAL.value, int(Priority.NORMAL),
                JobStatus.COMPLETED.value, "claude-code-subscription",
                json.dumps(params), "{}",
                "2025-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _read_jobs_params(db_path: str, job_id: str) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT params FROM jobs WHERE job_id=?", (job_id,),
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0] or "{}") if row else {}


def _read_schedule_params(db_path: str, sid: int) -> dict:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT params FROM job_schedules WHERE id=?", (sid,),
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0] or "{}") if row else {}


async def test_scrub_removes_token_keeps_other_params(db_path):
    store = JobStore(db_path=str(db_path))
    _insert_legacy_job(
        str(db_path),
        job_id="legacy-job-1",
        params={
            "owner": "alice", "repo": "myrepo", "repo_type": "local",
            "language": "en", "local_path": "/tmp/x",
            "token": "leak-me-please",           # T1 leak
            "access_token": "another-leak",
            "password": "hunter2",
            "secret": "more-leaks",
            "custom_guidance": "keep me",
        },
    )

    result = await store.scrub_legacy_tokens()
    assert result == {"jobs_scrubbed": 1, "schedules_scrubbed": 0}

    persisted = _read_jobs_params(str(db_path), "legacy-job-1")
    # All sensitive keys gone.
    for k in ("token", "access_token", "password", "secret"):
        assert k not in persisted, f"{k!r} survived the scrub: {persisted}"
    # Other params survived intact.
    assert persisted["custom_guidance"] == "keep me"
    assert persisted["local_path"] == "/tmp/x"
    assert persisted["owner"] == "alice"


async def test_scrub_removes_token_from_schedule(db_path):
    store = JobStore(db_path=str(db_path))
    # Insert a schedule with a leaky `token` in its params blob.
    await store.upsert_schedule(
        job_type=JobType.STALE_UPDATE, repo_key=REPO_KEY,
        cron="0 2 * * *",
        params={
            "owner": "alice", "repo": "myrepo", "repo_type": "local",
            "language": "en", "local_path": "/tmp/x",
            "token": "schedule-leak",
        },
    )

    result = await store.scrub_legacy_tokens()
    assert result["schedules_scrubbed"] == 1

    schedules = await store.list_schedules()
    assert len(schedules) == 1
    persisted = _read_schedule_params(str(db_path), schedules[0].id)
    assert "token" not in persisted
    assert persisted["local_path"] == "/tmp/x"


async def test_scrub_is_idempotent(db_path):
    store = JobStore(db_path=str(db_path))
    _insert_legacy_job(
        str(db_path),
        job_id="legacy-job-2",
        params={"owner": "alice", "token": "leak"},
    )

    first = await store.scrub_legacy_tokens()
    assert first["jobs_scrubbed"] == 1

    # Second pass — nothing left to scrub.
    second = await store.scrub_legacy_tokens()
    assert second == {"jobs_scrubbed": 0, "schedules_scrubbed": 0}


async def test_scrub_handles_rows_without_token(db_path):
    """Rows whose params have none of the sensitive keys must be untouched
    and not counted."""
    store = JobStore(db_path=str(db_path))
    clean_params = {
        "owner": "alice", "repo": "myrepo", "repo_type": "local",
        "language": "en", "local_path": "/tmp/x",
    }
    _insert_legacy_job(
        str(db_path), job_id="clean-job", params=clean_params,
    )

    result = await store.scrub_legacy_tokens()
    assert result == {"jobs_scrubbed": 0, "schedules_scrubbed": 0}

    # Params bit-equal preserved.
    assert _read_jobs_params(str(db_path), "clean-job") == clean_params


async def test_scrub_handles_malformed_params_json(db_path):
    """A row with non-JSON params must not crash the scrub — it is
    silently skipped (legacy data corruption is not the scrub's problem)."""
    store = JobStore(db_path=str(db_path))
    # Direct insert with bad JSON to simulate corruption.
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            INSERT INTO jobs (
                job_id, job_type, repo_key, params_hash, trigger, priority,
                status, provider, params, progress, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "broken-job", JobType.GENERATE_WIKI.value, REPO_KEY, "phash",
                TriggerType.MANUAL.value, int(Priority.NORMAL),
                JobStatus.COMPLETED.value, "claude-code-subscription",
                # The scrub SELECTs WHERE params LIKE '%token%', so embed
                # "token" verbatim into the malformed blob to be sure it's
                # considered.
                '{"token":"unterminated', "{}",
                "2025-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # Must not raise.
    result = await store.scrub_legacy_tokens()
    assert result == {"jobs_scrubbed": 0, "schedules_scrubbed": 0}

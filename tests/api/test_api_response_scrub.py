"""Defense-in-depth: even if a sensitive key SOMEHOW landed in `jobs.params`
(legacy row pre-scrub, bug, manual DB tampering), the API response MUST NOT
re-emit it.

Pinned by `api.api._scrub_params_for_response`, which strips
`_SENSITIVE_PARAM_KEYS = ("token", "access_token", "password", "secret")`
from every response that serializes a job/schedule params dict.

Endpoints exercised:
- `GET /api/jobs/{job_id}` (single)
- `GET /api/jobs` (list)
- `GET /api/schedules`
- `POST /api/jobs/trigger/{job_type}` 409 conflict body (`existing_params`)
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from api.job_model import (
    JobType, JobStatus, Priority, TriggerType, make_repo_key,
)


pytestmark = pytest.mark.integration


OWNER = "alice"
REPO = "myrepo"
REPO_TYPE = "local"
LANG = "en"
PROVIDER = "claude-code-subscription"
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
LEAKY_TOKEN = "ghp_thisShouldNeverEscapeViaAPI_42"
LEAKY_PARAMS = {
    "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
    "language": LANG, "local_path": "/tmp/x", "provider": PROVIDER,
    "branch": "main",
    "token": LEAKY_TOKEN,
    "access_token": "leak-access",
    "password": "leak-password",
    "secret": "leak-secret",
}


def _insert_leaky_job(db_path: str, job_id: str) -> None:
    """Bypass the API and insert a row with `token`/etc. in params, simulating
    a legacy/corrupted row that scrub_legacy_tokens hasn't touched yet."""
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
                TriggerType.MANUAL.value, int(Priority.HIGH),
                JobStatus.COMPLETED.value, PROVIDER,
                json.dumps(LEAKY_PARAMS), "{}",
                "2025-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_leaky_schedule(db_path: str) -> int:
    """Direct-insert a schedule whose params contain sensitive keys."""
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute(
            """
            INSERT INTO job_schedules (job_type, repo_key, cron, enabled, params)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                JobType.STALE_UPDATE.value, REPO_KEY,
                "0 2 * * *", 1, json.dumps(LEAKY_PARAMS),
            ),
        )
        conn.commit()
        return int(cur.lastrowid or 0)
    finally:
        conn.close()


@pytest.fixture
async def http_client(monkeypatch):
    """ASGI client + lifespan."""
    import httpx
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    # The lifespan calls scrub_legacy_tokens() on startup — but we want to
    # INSERT the leaky row AFTER startup, so scrub runs on an empty DB.
    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        async with app.router.lifespan_context(app):
            yield {"client": c, "app": app}


async def test_get_jobs_id_scrubs_sensitive_keys(http_client, monkeypatch):
    import os as _os
    db_path = _os.environ["PRELUDE_DB_PATH"]
    job_id = "leaky-1"
    _insert_leaky_job(db_path, job_id)

    client = http_client["client"]
    resp = await client.get(f"/api/jobs/{job_id}")
    assert resp.status_code == 200, resp.text

    body = resp.json()
    params = body["params"]
    for k in ("token", "access_token", "password", "secret"):
        assert k not in params, f"{k!r} leaked via /api/jobs/{{id}}: {params}"
    # And the raw token string MUST NOT appear anywhere in the wire bytes.
    assert LEAKY_TOKEN not in resp.text


async def test_get_jobs_list_scrubs_sensitive_keys(http_client, monkeypatch):
    import os as _os
    db_path = _os.environ["PRELUDE_DB_PATH"]
    _insert_leaky_job(db_path, "leaky-2")

    client = http_client["client"]
    resp = await client.get("/api/jobs", params={"repo_key": REPO_KEY})
    assert resp.status_code == 200, resp.text

    rows = resp.json()
    assert len(rows) >= 1
    for row in rows:
        for k in ("token", "access_token", "password", "secret"):
            assert k not in row["params"], (
                f"{k!r} leaked via /api/jobs list: {row['params']}"
            )
    assert LEAKY_TOKEN not in resp.text


async def test_get_schedules_scrubs_sensitive_keys(http_client, monkeypatch):
    import os as _os
    db_path = _os.environ["PRELUDE_DB_PATH"]
    _insert_leaky_schedule(db_path)

    client = http_client["client"]
    resp = await client.get("/api/schedules")
    assert resp.status_code == 200, resp.text

    schedules = resp.json()
    assert len(schedules) >= 1
    for sched in schedules:
        for k in ("token", "access_token", "password", "secret"):
            assert k not in sched["params"], (
                f"{k!r} leaked via /api/schedules: {sched['params']}"
            )
    assert LEAKY_TOKEN not in resp.text


async def test_trigger_409_existing_params_scrubbed(http_client, monkeypatch):
    """The trigger 409 idempotency response includes the active job's
    `existing_params` — those MUST be scrubbed too."""
    from cryptography.fernet import Fernet
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())

    import os as _os
    db_path = _os.environ["PRELUDE_DB_PATH"]

    # Direct-insert an ACTIVE job that already holds a leaky token; the
    # next trigger with different params (none) will collide and the API
    # surfaces the existing_params dict in the 409 detail.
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
                "active-leaky", JobType.GENERATE_WIKI.value,
                make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main"),
                "phash-original",
                TriggerType.MANUAL.value, int(Priority.HIGH),
                JobStatus.PENDING.value, PROVIDER,
                json.dumps(LEAKY_PARAMS), "{}",
                "2025-01-01T00:00:00+00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # Install a no-op handler so the executor doesn't run the leaky job.
    from api import jobs as jobs_pkg
    saved = dict(jobs_pkg.JOB_HANDLERS)
    proceed = asyncio.Event()

    async def stub(_job, _store):
        await proceed.wait()

    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = stub

    try:
        client = http_client["client"]
        body = {
            "repo_key": make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main"),
            "params": {
                "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "local_path": "/tmp/x",
                "provider": PROVIDER, "branch": "main",
                "custom_guidance": "different-from-active-job",
            },
        }
        resp = await client.post(
            "/api/jobs/trigger/GENERATE_WIKI", json=body,
        )
        # Expect 409 — same (job_type, repo_key) but different params hash.
        assert resp.status_code == 409, resp.text
        detail = resp.json()["detail"]
        assert detail["error"] == "idempotency_conflict"
        existing = detail["existing_params"]
        for k in ("token", "access_token", "password", "secret"):
            assert k not in existing, (
                f"{k!r} leaked via 409 existing_params: {existing}"
            )
        # And the wire form must not contain the literal token string.
        assert LEAKY_TOKEN not in resp.text
    finally:
        proceed.set()
        jobs_pkg.JOB_HANDLERS.clear()
        jobs_pkg.JOB_HANDLERS.update(saved)

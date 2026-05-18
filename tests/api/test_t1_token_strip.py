"""T1: never persist the raw token in `jobs.params`.

Both job-creation entry points (`POST /api/wiki/generate` and
`POST /api/jobs/trigger/GENERATE_WIKI`) must:
  - pop `token` from the body params before `JobStore.create_job`,
  - encrypt+store under (repo_key, "token") via the secret store,
  - leave the DB `jobs.params` JSON without a `token` key.

When no PRELUDE_SECRET_KEY is configured, BOTH endpoints fail-closed with
503 if a token is supplied (no silent plaintext fallback).
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from api.job_model import JobType, make_repo_key


pytestmark = pytest.mark.integration


OWNER = "alice"
REPO = "myrepo"
REPO_TYPE = "local"
LANG = "en"
PROVIDER = "claude-code-subscription"
# Phase 4 E (no backward compat): HTTP-API tests use 5-part keys.
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
PARAMS_BASE = {
    "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
    "language": LANG, "local_path": "/tmp/x", "provider": PROVIDER,
    "branch": "main",
}
TOKEN_VALUE = "ghp_aSecretFakeTokenForTestsOnly_42"


@pytest.fixture
async def lifespan_client(monkeypatch):
    """ASGI client + lifespan, with a freshly-stubbed GENERATE_WIKI handler
    so the executor never tries to spawn a real wiki run."""
    import httpx
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)

    from api import jobs as jobs_pkg
    snapshot = dict(jobs_pkg.JOB_HANDLERS)

    proceed = asyncio.Event()

    async def stub(_job, _store):
        await proceed.wait()

    jobs_pkg.JOB_HANDLERS[JobType.GENERATE_WIKI] = stub
    jobs_pkg.JOB_HANDLERS[JobType.STALE_UPDATE] = stub

    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        async with app.router.lifespan_context(app):
            yield {"client": c, "app": app, "proceed": proceed}

    jobs_pkg.JOB_HANDLERS.clear()
    jobs_pkg.JOB_HANDLERS.update(snapshot)


def _read_jobs_params_raw(db_path: str, job_id: str) -> dict:
    """Look at the raw DB JSON for `jobs.params` so we test what was actually
    persisted (not just the API's scrubbed response)."""
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT params FROM jobs WHERE job_id = ?", (job_id,),
        ).fetchone()
    finally:
        conn.close()
    return json.loads(row[0] or "{}") if row else {}


# ---------------------------------------------------------------------------
# /api/wiki/generate
# ---------------------------------------------------------------------------

async def test_wiki_generate_strips_token_and_encrypts(
    lifespan_client, monkeypatch,
):
    """A token in the wiki-generate body must:
      - be removed from the persisted jobs.params,
      - land in repo_secrets as ciphertext (has_secret == True),
      - never appear in the API response.
    """
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    db_path = Path(monkeypatch.undo.__self__.getenv("PRELUDE_DB_PATH")) \
        if False else None  # placeholder, replaced below
    # The autouse conftest fixture sets PRELUDE_DB_PATH; read it via env.
    import os as _os
    db_path = _os.environ["PRELUDE_DB_PATH"]

    client = lifespan_client["client"]
    app = lifespan_client["app"]

    body = {
        **PARAMS_BASE,
        "token": TOKEN_VALUE,
        "repo_url": f"https://github.com/{OWNER}/{REPO}",
        # Pass `branch` explicitly so the endpoint skips the live
        # `git ls-remote` / `git rev-parse` lookup (resolve_canonical_branch
        # short-circuits when requested_branch is non-empty).
        "branch": "main",
    }
    resp = await client.post("/api/wiki/generate", json=body)
    assert resp.status_code == 200, resp.text
    # Response must NOT echo the raw token.
    assert TOKEN_VALUE not in resp.text

    job_id = resp.json()["job_id"]

    # 1) Persisted params: no `token` key in jobs.params.
    persisted = _read_jobs_params_raw(db_path, job_id)
    assert "token" not in persisted, f"token leaked into jobs.params: {persisted}"
    # And the rest of the params survive intact.
    assert persisted.get("owner") == OWNER
    assert persisted.get("repo") == REPO

    # 2) Ciphertext lives in repo_secrets keyed by repo_key.
    # The branch-aware repo_key uses the resolved canonical branch — match it.
    store = app.state.store
    repo_key_from_request = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
    assert await store.has_secret(repo_key_from_request, "token") is True

    # 3) Round-trip — decrypted ct equals original.
    from api import secret_store
    ct = await store.get_secret_ct(repo_key_from_request, "token")
    assert secret_store.decrypt(ct) == TOKEN_VALUE

    lifespan_client["proceed"].set()


async def test_wiki_generate_503_without_key(lifespan_client, monkeypatch):
    """No PRELUDE_SECRET_KEY configured + token supplied → 503 fail-closed,
    no job created, no plaintext written anywhere."""
    monkeypatch.delenv("PRELUDE_SECRET_KEY", raising=False)
    monkeypatch.delenv("PRELUDE_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("PRELUDE_TEST_DISABLE_SECRET_AUTOGEN", "1")

    client = lifespan_client["client"]
    body = {
        **PARAMS_BASE,
        "token": TOKEN_VALUE,
        "repo_url": f"https://github.com/{OWNER}/{REPO}",
        "branch": "main",
    }
    resp = await client.post("/api/wiki/generate", json=body)
    assert resp.status_code == 503, resp.text
    assert TOKEN_VALUE not in resp.text

    # No job should have been created.
    list_resp = await client.get(
        "/api/jobs", params={"repo_key": make_repo_key(
            REPO_TYPE, OWNER, REPO, LANG, "main")},
    )
    assert list_resp.status_code == 200
    assert list_resp.json() == []

    lifespan_client["proceed"].set()


# ---------------------------------------------------------------------------
# /api/jobs/trigger/{job_type}
# ---------------------------------------------------------------------------

async def test_trigger_strips_token_and_encrypts(
    lifespan_client, monkeypatch,
):
    """A token in the trigger body.params must:
      - be removed from the persisted jobs.params,
      - land in repo_secrets as ciphertext.
    """
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    import os as _os
    db_path = _os.environ["PRELUDE_DB_PATH"]

    client = lifespan_client["client"]
    app = lifespan_client["app"]

    # GENERATE_WIKI's trigger path also goes through resolve_canonical_branch
    # — supply branch explicitly so it short-circuits (no real git lookup).
    branched_repo_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
    body = {
        "repo_key": branched_repo_key,
        "params": {**PARAMS_BASE, "token": TOKEN_VALUE, "branch": "main"},
    }
    resp = await client.post("/api/jobs/trigger/GENERATE_WIKI", json=body)
    assert resp.status_code == 200, resp.text
    assert TOKEN_VALUE not in resp.text
    job_id = resp.json()["job_id"]

    persisted = _read_jobs_params_raw(db_path, job_id)
    assert "token" not in persisted, f"token leaked: {persisted}"

    store = app.state.store
    assert await store.has_secret(branched_repo_key, "token") is True

    lifespan_client["proceed"].set()


async def test_trigger_503_without_key(lifespan_client, monkeypatch):
    monkeypatch.delenv("PRELUDE_SECRET_KEY", raising=False)
    monkeypatch.delenv("PRELUDE_SECRET_KEY_FILE", raising=False)
    monkeypatch.setenv("PRELUDE_TEST_DISABLE_SECRET_AUTOGEN", "1")

    client = lifespan_client["client"]
    branched_repo_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
    body = {
        "repo_key": branched_repo_key,
        "params": {**PARAMS_BASE, "token": TOKEN_VALUE, "branch": "main"},
    }
    resp = await client.post("/api/jobs/trigger/GENERATE_WIKI", json=body)
    assert resp.status_code == 503, resp.text
    assert TOKEN_VALUE not in resp.text

    list_resp = await client.get(
        "/api/jobs", params={"repo_key": branched_repo_key},
    )
    assert list_resp.json() == []

    lifespan_client["proceed"].set()

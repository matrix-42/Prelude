"""Danger zone D6 (token-expiry design, danger-zone registry): storing a
token through the GENERATE path is PASSIVE.

`POST /api/wiki/generate` with a token encrypts + persists it under the
5-part repo_key (T1, pinned in test_t1_token_strip.py) — and does NOTHING
else: no recovery STALE_UPDATE job, no expiry probe. Recovery + probe are
the `PUT /api/secrets/token` endpoint's contract only; wiring them into the
generate path would fire spurious update jobs / network probes on every
onboard.

Fixture pattern mirrors test_t1_token_strip.py: the GENERATE_WIKI handler is
stubbed to block on an event so the live executor can't run a real
generation.
"""
from __future__ import annotations

import asyncio

import pytest
from cryptography.fernet import Fernet

from api.job_model import JobType, make_repo_key


pytestmark = pytest.mark.api


OWNER = "alice"
REPO = "myrepo"
REPO_TYPE = "local"
LANG = "en"
PROVIDER = "claude-code-subscription"
REPO_KEY = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, "main")
TOKEN_VALUE = "ghp_aSecretFakeTokenForTestsOnly_42"


@pytest.fixture
async def lifespan_client(monkeypatch):
    """ASGI client + lifespan, with the GENERATE_WIKI handler stubbed so the
    executor never spawns a real wiki run (same shape as test_t1_token_strip).
    """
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


async def test_generate_path_token_write_is_passive(lifespan_client, monkeypatch):
    """D6: a token submitted at generate time is stored (fresh metadata) —
    but NO recovery job is created and NO expiry probe fires."""
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    # Remove the hermeticity kill-switch so an accidental probe would be
    # VISIBLE on the spy (with the flag set, a probe call would silently
    # no-op and this test could pass vacuously).
    monkeypatch.delenv("PRELUDE_TOKEN_PROBE_DISABLED", raising=False)
    import api.git_token_probe as gtp
    probe_calls: list = []

    def spy_probe(*args, **kwargs):
        probe_calls.append((args, kwargs))
        return ("2099-01-01", None)

    monkeypatch.setattr(gtp, "probe_expiry", spy_probe)

    client = lifespan_client["client"]
    app = lifespan_client["app"]

    body = {
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "local_path": "/tmp/x", "provider": PROVIDER,
        "repo_url": f"https://github.com/{OWNER}/{REPO}",
        # Explicit branch → resolve_canonical_branch short-circuits (no
        # real git lookup).
        "branch": "main",
        "token": TOKEN_VALUE,
    }
    resp = await client.post("/api/wiki/generate", json=body)
    assert resp.status_code == 200, resp.text
    assert TOKEN_VALUE not in resp.text

    store = app.state.store

    # The token WAS stored (T1) — with FRESH metadata (the write resets any
    # probe state; nothing has verified this credential yet).
    assert await store.has_secret(REPO_KEY, "token") is True
    meta = await store.get_secret_meta(REPO_KEY, "token")
    assert meta["expires_at"] is None
    assert meta["verified_at"] is None
    assert meta["probe_error"] is None
    assert meta["auth_fail_count"] == 0

    # D6 core: the ONLY job for this repo is the GENERATE_WIKI itself —
    # no recovery STALE_UPDATE was conjured by the token write.
    jobs = await store.list_jobs(repo_key=REPO_KEY, limit=50)
    assert [j.job_type for j in jobs] == [JobType.GENERATE_WIKI], (
        f"unexpected jobs spawned by the generate-path token write: "
        f"{[(j.job_type, j.status) for j in jobs]}"
    )
    assert await store.get_active_jobs(JobType.STALE_UPDATE, REPO_KEY) == []

    # D6 core: the expiry probe never fired.
    assert probe_calls == []

    # The generate response carries no recovery fields (that vocabulary
    # belongs to PUT /api/secrets/token only).
    assert "recovery_status" not in resp.json()

    lifespan_client["proceed"].set()

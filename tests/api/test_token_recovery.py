"""Danger zones D3 + D10 (token-expiry design, danger-zone registry):
PUT /api/secrets/token recovery branching, sibling propagation, and the
precise PENDING-wake operation.
"""
from __future__ import annotations

import sqlite3

import pytest
from cryptography.fernet import Fernet

from api import wiki_storage
from api.job_model import JobStatus, JobType, TriggerType, Priority, make_repo_key

pytestmark = pytest.mark.api

RK = make_repo_key("local", "alice", "tokrepo", "en", "main")
RK_SIB = make_repo_key("local", "alice", "tokrepo", "en", "dev")
RK_OTHER = make_repo_key("local", "alice", "otherrepo", "en", "main")
NEW_TOKEN = "glpat-newTestTokenValue42x"


@pytest.fixture
def lifespan_client(monkeypatch):
    import httpx
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    from api.api import app
    transport = httpx.ASGITransport(app=app)

    async def _gen():
        async with httpx.AsyncClient(transport=transport,
                                     base_url="http://testserver") as c:
            async with app.router.lifespan_context(app):
                yield {"client": c, "app": app}
    return _gen


def _seed_wiki(repo="tokrepo", branch="main", local_path="/tmp/nonexistent"):
    """generation.yaml on disk → branch_for_key resolves → recovery eligible."""
    wiki_storage.ensure_storage_dir("alice", repo, "local", "en", branch)
    sd = wiki_storage.get_storage_dir("alice", repo, "local", "en", branch)
    wiki_storage.update_generation_yaml_safe(sd, {
        "init": {"owner": "alice", "repo": repo, "repo_type": "local",
                 "language": "en", "branch": branch, "subfolder": "",
                 "repo_path": local_path},
        "git": {"branch": branch, "commit_sha": "0" * 40},
    })


async def _mk_job(store, status: JobStatus, retry_at=None):
    from api.job_model import PreludeJob
    import uuid as _uuid
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=RK,
        params={"owner": "alice", "repo": "tokrepo", "repo_type": "local",
                "language": "en", "branch": "main"},
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription")
    if status != JobStatus.PENDING:
        if status == JobStatus.RATE_LIMITED:
            await store.transition(job.job_id, JobStatus.RUNNING)
            await store.update_resume_context(job.job_id, {"phase": "test"})
        await store.transition(job.job_id, status)
    if retry_at is not None:
        conn = sqlite3.connect(store._db_path)
        conn.execute("UPDATE jobs SET retry_at=? WHERE job_id=?",
                     (retry_at, job.job_id))
        conn.commit(); conn.close()
    return job


# --- recovery branches (D3) -------------------------------------------------

async def test_recovery_created_when_no_active_job(lifespan_client):
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        _seed_wiki()
        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN})
        body = r.json()
        assert body["recovery_status"] == "created", body
        job = await app.state.store.get_job(body["recovery_job_id"])
        assert job.job_type == JobType.STALE_UPDATE
        assert job.repo_key == RK
        break


async def test_recovery_wakes_pending_backoff(lifespan_client, monkeypatch):
    """Woken = retry_at cleared, NOTHING else mutated.

    Determinism fix (dual-review finding): the lifespan app runs a LIVE
    executor whose dispatch loop could claim the job in two windows —
    between create_job and the direct retry_at write (the row is briefly
    PENDING with retry_at NULL), and right after the wake (flipping it to
    RUNNING or beyond before the assertions). Both windows are closed by
    stubbing JobStore.dequeue_next to never hand out jobs: the wake
    semantics under test are store-side and don't involve the dispatcher.
    """
    from api.job_store import JobStore

    async def _no_dequeue(self, *_a, **_kw):
        return None

    monkeypatch.setattr(JobStore, "dequeue_next", _no_dequeue)
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        _seed_wiki()
        store = app.state.store
        job = await _mk_job(store, JobStatus.PENDING,
                            retry_at="2099-01-01T00:00:00+00:00")
        before = await store.get_job(job.job_id)
        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN})
        body = r.json()
        assert body["recovery_status"] == "woken"
        assert body["recovery_job_id"] == job.job_id
        after = await store.get_job(job.job_id)
        assert after.retry_at is None                      # backoff cleared
        assert after.retry_count == before.retry_count     # counters untouched
        assert after.status == JobStatus.PENDING
        break


async def test_recovery_waits_for_running_job(lifespan_client):
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        _seed_wiki()
        store = app.state.store
        job = await _mk_job(store, JobStatus.RUNNING)
        n_before = len(await store.list_jobs(repo_key=RK, limit=50))
        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN})
        body = r.json()
        assert body["recovery_status"] == "waiting_active"
        assert body["recovery_job_id"] == job.job_id
        n_after = len(await store.list_jobs(repo_key=RK, limit=50))
        assert n_after == n_before                         # no new job
        assert (await store.get_job(job.job_id)).status == JobStatus.RUNNING
        break


# --- sibling propagation (D3) ------------------------------------------------

async def test_siblings_updated_same_repo_only(lifespan_client):
    from api import secret_store
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        # Pre-existing token copies: a true sibling and a foreign repo.
        await store.put_secret_ct(RK_SIB, "token", secret_store.encrypt("OLD-SIB"))
        await store.put_secret_ct(RK_OTHER, "token", secret_store.encrypt("OLD-OTHER"))
        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN})
        assert r.status_code == 200
        assert secret_store.decrypt(
            await store.get_secret_ct(RK_SIB, "token")) == NEW_TOKEN
        assert secret_store.decrypt(
            await store.get_secret_ct(RK_OTHER, "token")) == "OLD-OTHER"
        break


async def test_siblings_opt_out(lifespan_client):
    from api import secret_store
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        await store.put_secret_ct(RK_SIB, "token", secret_store.encrypt("OLD-SIB"))
        await client.put("/api/secrets/token",
                         json={"repo_key": RK, "token": NEW_TOKEN,
                               "apply_to_siblings": False})
        assert secret_store.decrypt(
            await store.get_secret_ct(RK_SIB, "token")) == "OLD-SIB"
        break


# --- sibling recovery (dual-review finding) -----------------------------------

async def test_sibling_recovery_one_entry_per_sibling(lifespan_client):
    """A sibling that received the new credential recovers TOO: the PUT
    response's `sibling_recovery` carries one entry per sibling with its own
    recovery outcome — here a fresh STALE_UPDATE under the SIBLING's key,
    distinct from the primary's recovery job."""
    from api import secret_store
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        # TWO wikis of the same repo (main + dev), both with a wiki dir on
        # disk (branch_for_key resolves → recovery eligible) and the sibling
        # already holding its own token copy (joins the apply set).
        _seed_wiki(branch="main")
        _seed_wiki(branch="dev")
        await store.put_secret_ct(RK_SIB, "token",
                                  secret_store.encrypt("OLD-SIB"))

        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN,
                                   "apply_to_siblings": True})
        assert r.status_code == 200
        body = r.json()
        assert body["recovery_status"] == "created", body

        sib = body["sibling_recovery"]
        assert [e["repo_key"] for e in sib] == [RK_SIB]
        assert sib[0]["recovery_status"] == "created", sib
        assert sib[0]["recovery_job_id"]
        assert sib[0]["recovery_job_id"] != body["recovery_job_id"]

        # The sibling's recovery job targets the SIBLING's identity.
        sj = await store.get_job(sib[0]["recovery_job_id"])
        assert sj.repo_key == RK_SIB
        assert sj.job_type == JobType.STALE_UPDATE
        pj = await store.get_job(body["recovery_job_id"])
        assert pj.repo_key == RK
        break


async def test_sibling_recovery_empty_on_opt_out(lifespan_client):
    """apply_to_siblings=false → no sibling writes, so no sibling recovery:
    the response's sibling_recovery is exactly []."""
    from api import secret_store
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        _seed_wiki(branch="main")
        _seed_wiki(branch="dev")
        await store.put_secret_ct(RK_SIB, "token",
                                  secret_store.encrypt("OLD-SIB"))

        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN,
                                   "apply_to_siblings": False})
        assert r.status_code == 200
        body = r.json()
        assert body["sibling_recovery"] == []
        # The primary still recovers for itself.
        assert body["recovery_status"] == "created"
        break


async def test_branch_metadata_error_reports_unavailable(
    lifespan_client, monkeypatch,
):
    """A transient FS error while reading the wiki's branch metadata must be
    reported honestly as 'unavailable' — NOT 'skipped_no_wiki' (the wiki may
    well exist) — and must never fail the token save itself (still 200)."""
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]

        def _boom(_key):
            raise wiki_storage.BranchMetadataError(
                "simulated unreadable generation.yaml")

        monkeypatch.setattr(wiki_storage, "branch_for_key", _boom)
        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN})
        assert r.status_code == 200
        body = r.json()
        assert body["stored"] is True
        assert body["recovery_status"] == "unavailable"
        assert "metadata" in body.get("recovery_detail", "")
        # And the token WAS stored despite the recovery hiccup.
        store = app.state.store
        assert await store.has_secret(RK, "token")
        break


# --- the wake primitive itself (D10) -----------------------------------------

async def test_wake_pending_job_is_surgical(tmp_path):
    from api.job_store import JobStore
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    pending = await _mk_job(store, JobStatus.PENDING,
                            retry_at="2099-01-01T00:00:00+00:00")
    running = await _mk_job_other(store, JobStatus.RUNNING)
    assert await store.wake_pending_job(pending.job_id) is True
    assert (await store.get_job(pending.job_id)).retry_at is None
    # RUNNING job: refused, untouched.
    assert await store.wake_pending_job(running.job_id) is False
    assert (await store.get_job(running.job_id)).status == JobStatus.RUNNING
    # PENDING without backoff: nothing to wake.
    assert await store.wake_pending_job(pending.job_id) is False


async def _mk_job_other(store, status):
    from api.job_model import JobStatus as JS
    job = await store.create_job(
        job_type=JobType.STALE_UPDATE, repo_key=RK_OTHER,
        params={"owner": "alice", "repo": "otherrepo", "repo_type": "local",
                "language": "en", "branch": "main"},
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider="claude-code-subscription")
    if status != JS.PENDING:
        await store.transition(job.job_id, status)
    return job


async def test_wake_never_touches_rate_limited(tmp_path):
    """D10 registry: RATE_LIMITED must never be woken/altered."""
    from api.job_store import JobStore
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    job = await _mk_job(store, JobStatus.RATE_LIMITED,
                        retry_at="2099-01-01T00:00:00+00:00")
    assert await store.wake_pending_job(job.job_id) is False
    after = await store.get_job(job.job_id)
    assert after.status == JobStatus.RATE_LIMITED
    assert after.retry_at is not None


async def test_put_probe_explosion_is_fail_open(lifespan_client, monkeypatch):
    """D3 registry: a probe that raises (or times out) must not fail the PUT."""
    import api.git_token_probe as gtp
    monkeypatch.delenv("PRELUDE_TOKEN_PROBE_DISABLED", raising=False)
    monkeypatch.setattr(gtp, "probe_expiry",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    gen = lifespan_client()
    async for ctx in gen:
        client = ctx["client"]
        r = await client.put("/api/secrets/token",
                             json={"repo_key": RK, "token": NEW_TOKEN})
        assert r.status_code == 200
        assert r.json()["state"] == "unknown"      # degraded, not broken
        break


async def test_put_audit_records_sibling_scope_without_token(lifespan_client):
    """D3 registry: audit carries {apply_to_siblings, affected_count}, and the
    raw token value never lands in the audit row."""
    from api import secret_store
    gen = lifespan_client()
    async for ctx in gen:
        client, app = ctx["client"], ctx["app"]
        store = app.state.store
        await store.put_secret_ct(RK_SIB, "token", secret_store.encrypt("OLD"))
        await client.put("/api/secrets/token",
                         json={"repo_key": RK, "token": NEW_TOKEN})
        conn = sqlite3.connect(store._db_path)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT detail FROM audit_log WHERE action='secret.store' "
            "ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        assert row is not None
        import json as _json
        detail = _json.loads(row["detail"])
        assert detail["apply_to_siblings"] is True
        assert detail["affected_count"] == 2
        assert NEW_TOKEN not in row["detail"]
        break

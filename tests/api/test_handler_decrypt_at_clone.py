"""GENERATE_WIKI handler decrypts the stored token at clone time.

The handler's contract (`api/jobs/generate_wiki.py::handle_generate_wiki`):
  - `params` is the dict persisted in `jobs.params` (no `token` key —
    stripped on create_job by `api/api.py`).
  - If a ciphertext exists under (repo_key, "token") in `repo_secrets`,
    the handler fetches it, decrypts via `api.secret_store.decrypt`, and
    injects `params['token']` BEFORE calling `_generate_single_repo`.
  - The injection lives in a LOCAL dict — it is NEVER re-persisted via
    `store.create_job` / `update_progress` / `update_resume_context`.
"""
from __future__ import annotations

import json

import pytest
from cryptography.fernet import Fernet

from api.job_model import (
    JobType, JobStatus, PreludeJob, Priority, TriggerType,
    make_repo_key, now_aware,
)
from api.job_store import JobStore


pytestmark = pytest.mark.integration


REPO_KEY = make_repo_key("local", "alice", "myrepo", "en", "main")
TOKEN_VALUE = "ghp_aSecretFakeTokenForTestsOnly_42"


async def test_handler_injects_decrypted_token_into_params(
    monkeypatch, tmp_path,
):
    """Happy path: ciphertext stored → handler decrypts → calls
    `_generate_single_repo(params=...)` with `params['token']` filled in."""
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    # Seed a stored, encrypted token.
    from api import secret_store
    await store.put_secret_ct(
        REPO_KEY, "token", secret_store.encrypt(TOKEN_VALUE),
    )

    # Create a real job whose params DO NOT contain a `token` key.
    job_params = {
        "owner": "alice", "repo": "myrepo", "repo_type": "local",
        "language": "en", "local_path": str(tmp_path / "src"),
        "provider": "claude-code-subscription", "branch": "main",
    }
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=job_params,
    )

    # Stub `_generate_single_repo` so the handler returns immediately and
    # we can capture the params dict it was called with.
    captured: dict = {}

    async def fake_generate_single_repo(*, params, progress_cb=None):
        captured["params"] = dict(params)  # snapshot before handler exits

    from api.jobs import generate_wiki as gw
    monkeypatch.setattr(gw, "_generate_single_repo", fake_generate_single_repo)

    await gw.handle_generate_wiki(job, store)

    assert "params" in captured, "_generate_single_repo was never called"
    assert captured["params"].get("token") == TOKEN_VALUE, (
        f"handler did not inject decrypted token; got: "
        f"{captured['params'].get('token')!r}"
    )

    # Persistence guarantee: handler's local mutation MUST NOT bleed back
    # into the row. Re-read the stored params and check no token leak.
    refetched = await store.get_job(job.job_id)
    assert refetched is not None
    persisted = json.loads(refetched.params or "{}")
    assert "token" not in persisted, (
        f"handler accidentally re-persisted token into jobs.params: {persisted}"
    )


async def test_handler_skips_inject_when_no_ciphertext(monkeypatch, tmp_path):
    """No row in repo_secrets → handler does NOT add a `token` key."""
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    job_params = {
        "owner": "alice", "repo": "myrepo", "repo_type": "local",
        "language": "en", "local_path": str(tmp_path / "src"),
        "provider": "claude-code-subscription", "branch": "main",
    }
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=job_params,
    )

    captured: dict = {}

    async def fake_generate_single_repo(*, params, progress_cb=None):
        captured["params"] = dict(params)

    from api.jobs import generate_wiki as gw
    monkeypatch.setattr(gw, "_generate_single_repo", fake_generate_single_repo)

    await gw.handle_generate_wiki(job, store)

    assert "params" in captured
    # No ct → no injection. `token` must remain absent.
    assert "token" not in captured["params"]


async def test_handler_skips_inject_when_decrypt_fails(monkeypatch, tmp_path):
    """Ciphertext is present but the configured key cannot decrypt it (e.g.
    key was rotated). secret_store.decrypt() returns None → handler must
    NOT set params['token'] to None (handler reads `if pt:` so a None
    plaintext is treated as 'no usable secret')."""
    # Configure with key A and seed ciphertext.
    key_a = Fernet.generate_key().decode()
    monkeypatch.setenv("PRELUDE_SECRET_KEY", key_a)

    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    from api import secret_store
    await store.put_secret_ct(
        REPO_KEY, "token", secret_store.encrypt(TOKEN_VALUE),
    )

    # Rotate to key B → existing ct can no longer be decrypted.
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())

    job_params = {
        "owner": "alice", "repo": "myrepo", "repo_type": "local",
        "language": "en", "local_path": str(tmp_path / "src"),
        "provider": "claude-code-subscription", "branch": "main",
    }
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=job_params,
    )

    captured: dict = {}

    async def fake_generate_single_repo(*, params, progress_cb=None):
        captured["params"] = dict(params)

    from api.jobs import generate_wiki as gw
    monkeypatch.setattr(gw, "_generate_single_repo", fake_generate_single_repo)

    await gw.handle_generate_wiki(job, store)

    assert "params" in captured
    # decrypt returned None → handler skips the injection rather than
    # setting params['token'] = None.
    assert captured["params"].get("token") is None or "token" not in captured["params"]


async def test_handler_preserves_token_when_already_in_params(
    monkeypatch, tmp_path,
):
    """If for some reason params already has a `token` (test harness, or
    upstream API didn't strip it), the handler must NOT overwrite it from
    the secret store. The store lookup is the FALLBACK path."""
    monkeypatch.setenv("PRELUDE_SECRET_KEY", Fernet.generate_key().decode())
    store = JobStore(db_path=str(tmp_path / "jobs.db"))

    # Seed a stored token that should NOT be loaded because params already
    # carries one.
    other_token = "tok-from-secret-store-DO-NOT-USE"
    from api import secret_store
    await store.put_secret_ct(
        REPO_KEY, "token", secret_store.encrypt(other_token),
    )

    job_params = {
        "owner": "alice", "repo": "myrepo", "repo_type": "local",
        "language": "en", "local_path": str(tmp_path / "src"),
        "provider": "claude-code-subscription", "branch": "main",
        "token": "tok-from-params-WIN",
    }
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_KEY,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=job_params,
    )

    captured: dict = {}

    async def fake_generate_single_repo(*, params, progress_cb=None):
        captured["params"] = dict(params)

    from api.jobs import generate_wiki as gw
    monkeypatch.setattr(gw, "_generate_single_repo", fake_generate_single_repo)

    await gw.handle_generate_wiki(job, store)

    assert captured["params"]["token"] == "tok-from-params-WIN"

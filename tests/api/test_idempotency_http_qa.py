"""HTTP-layer idempotency tests — TEST_COVERAGE.md §4.3.

Unblocked by slice 8 (`api.py: rewire endpoints + 409 conflict`). These
exercise the contract documented in SCHEDULER.md §"Idempotent create":

    - Same params for an active job → 200 with the same job_id.
    - Different semantically-relevant params for an active job → 409
      with `{error, existing_job_id, existing_params}` in the body.
    - Cosmetic-only differences (e.g. repo_url when local_path is set)
      → 200 same job_id.
    - First job COMPLETED → next POST creates a new job.
"""
from __future__ import annotations

import pytest

from api.job_model import JobStatus

pytestmark = pytest.mark.api


BASE_PARAMS = {
    "owner": "alice",
    "repo": "myrepo",
    "repo_type": "local",
    "language": "en",
    "local_path": "/tmp/x",
    "provider": "claude-code-subscription",
    # Phase 3: branch is part of wiki identity; tests supply an explicit
    # value so the canonical-branch resolver returns it immediately.
    "branch": "main",
}


# ---------------------------------------------------------------------------
# Same params → 200 + same job_id.
# ---------------------------------------------------------------------------

async def test_post_generate_same_params_returns_same_job_id(client):
    r1 = await client.post("/api/wiki/generate", json=BASE_PARAMS)
    assert r1.status_code == 200, r1.text
    job_id_1 = r1.json()["job_id"]

    r2 = await client.post("/api/wiki/generate", json=BASE_PARAMS)
    assert r2.status_code == 200, r2.text
    assert r2.json()["job_id"] == job_id_1, (
        "second identical POST must return the existing job_id"
    )


# ---------------------------------------------------------------------------
# Different `custom_guidance` → 409 with existing job's params in body.
# ---------------------------------------------------------------------------

async def test_post_generate_different_custom_guidance_returns_409(client):
    r1 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "custom_guidance": "focus on auth"})
    assert r1.status_code == 200, r1.text
    job_id_1 = r1.json()["job_id"]

    r2 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "custom_guidance": "focus on db"})
    assert r2.status_code == 409, r2.text
    body = r2.json()
    detail = body.get("detail", body)
    assert detail["error"] == "idempotency_conflict"
    assert detail["existing_job_id"] == job_id_1
    assert "custom_guidance" in detail["existing_params"]
    assert detail["existing_params"]["custom_guidance"] == "focus on auth"


# ---------------------------------------------------------------------------
# Different `excluded_dirs` → 409.
# ---------------------------------------------------------------------------

async def test_post_generate_different_excluded_dirs_returns_409(client):
    r1 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "excluded_dirs": "vendor"})
    assert r1.status_code == 200, r1.text

    r2 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "excluded_dirs": "node_modules"})
    assert r2.status_code == 409, r2.text


# ---------------------------------------------------------------------------
# Different `model` → 409.
# ---------------------------------------------------------------------------

async def test_post_generate_different_model_returns_409(client):
    r1 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "model": "sonnet"})
    assert r1.status_code == 200, r1.text

    r2 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "model": "opus"})
    assert r2.status_code == 409, r2.text


# ---------------------------------------------------------------------------
# Cosmetic-only difference (`repo_url`) → 200, same job_id.
# ---------------------------------------------------------------------------

async def test_post_generate_cosmetic_repo_url_diff_does_not_409(client):
    """`repo_url` is excluded from `params_hash` (SCHEDULER.md §params_hash).
    A second call differing only in repo_url must collapse onto the same job.
    """
    r1 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS, "repo_url": None})
    assert r1.status_code == 200, r1.text
    job_id_1 = r1.json()["job_id"]

    r2 = await client.post("/api/wiki/generate",
                           json={**BASE_PARAMS,
                                 "repo_url": "https://example.com/alice/myrepo"})
    assert r2.status_code == 200, r2.text
    assert r2.json()["job_id"] == job_id_1, (
        "repo_url is cosmetic and must not change params_hash"
    )


# ---------------------------------------------------------------------------
# After first job completes, a new POST creates a fresh job.
# ---------------------------------------------------------------------------

async def test_post_generate_after_completion_creates_fresh_job(client, app):
    """When the prior job is no longer active (COMPLETED/FAILED/CANCELLED),
    the next POST must create a new job — not 200/409 against the old one.
    """
    r1 = await client.post("/api/wiki/generate", json=BASE_PARAMS)
    assert r1.status_code == 200, r1.text
    job_id_1 = r1.json()["job_id"]

    # Mark the first job COMPLETED in the store. Use the cached store
    # (same instance as the endpoint reads, since both go through _get_store()
    # on the same app.state).
    store = app.state.store
    await store.transition(job_id_1, JobStatus.RUNNING)
    from api.job_model import now_aware
    await store.transition(job_id_1, JobStatus.COMPLETED,
                           completed_at=now_aware())

    r2 = await client.post("/api/wiki/generate", json=BASE_PARAMS)
    assert r2.status_code == 200, r2.text
    job_id_2 = r2.json()["job_id"]
    assert job_id_2 != job_id_1, (
        "second POST after the first job completed should create a new job"
    )

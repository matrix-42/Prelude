"""G5 — multi-provider quota matrix.

Existing scheduler/executor tests use one provider. This file exercises
the per-provider quota isolation:
  - dequeue_next filters by available providers.
  - Provider A unavailable does NOT block provider B's jobs.
  - Per-provider lock allows A and B to run in parallel (covered in
    test_job_executor_qa.py::test_different_providers_run_in_parallel
    — referenced here for completeness).
  - filter_providers honors quota_state across mixed shapes.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from api.job_model import (
    JobStatus,
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore


pytestmark = pytest.mark.api


REPO_A = make_repo_key("local", "alice", "repo_a", "en", "main")
REPO_B = make_repo_key("local", "bob", "repo_b", "en", "main")
PROVIDER_A = "claude-code-subscription"
PROVIDER_B = "fake-provider-b"
PARAMS_A = {"owner": "alice", "repo": "repo_a", "repo_type": "local",
            "language": "en", "local_path": "/tmp/a", "provider": PROVIDER_A}
PARAMS_B = {"owner": "bob", "repo": "repo_b", "repo_type": "local",
            "language": "en", "local_path": "/tmp/b", "provider": PROVIDER_B}


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Provider A unavailable does not block B's jobs from dequeuing.
# ---------------------------------------------------------------------------

async def test_unavailable_provider_does_not_block_other_provider_dequeue(store):
    job_a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER_A, params=PARAMS_A,
    )
    job_b = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_B,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER_B, params=PARAMS_B,
    )

    # Mark A unavailable; B remains healthy.
    await store.set_provider_unavailable(
        PROVIDER_A, reset_at=now_aware() + timedelta(hours=1),
    )

    available = await store.filter_providers({PROVIDER_A, PROVIDER_B})
    assert PROVIDER_B in available
    assert PROVIDER_A not in available

    picked = await store.dequeue_next(available)
    assert picked is not None
    assert picked.job_id == job_b.job_id
    assert picked.provider == PROVIDER_B

    # A's job stays PENDING — provider quota gate kept it back.
    a_refreshed = await store.get_job(job_a.job_id)
    assert a_refreshed.status == JobStatus.PENDING


# ---------------------------------------------------------------------------
# Both providers available — priority + age tie-breaks normally.
# ---------------------------------------------------------------------------

async def test_dequeue_with_both_providers_available_uses_priority_then_age(store):
    """URGENT B should beat NORMAL A even though A was created first."""
    await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER_A, params=PARAMS_A,
    )
    job_b = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_B,
        trigger=TriggerType.RATE_LIMIT_RESUME, priority=Priority.URGENT,
        provider=PROVIDER_B, params=PARAMS_B,
    )

    picked = await store.dequeue_next({PROVIDER_A, PROVIDER_B})
    assert picked.job_id == job_b.job_id


# ---------------------------------------------------------------------------
# Restoring A clears the gate for A's queued jobs.
# ---------------------------------------------------------------------------

async def test_set_provider_available_unlocks_a_queued_job(store):
    job_a = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=REPO_A,
        trigger=TriggerType.MANUAL, priority=Priority.NORMAL,
        provider=PROVIDER_A, params=PARAMS_A,
    )
    await store.set_provider_unavailable(
        PROVIDER_A, reset_at=now_aware() + timedelta(hours=1),
    )

    # Confirm A is gated out.
    available = await store.filter_providers({PROVIDER_A})
    assert PROVIDER_A not in available

    # Mark available; the gate clears immediately.
    await store.set_provider_available(PROVIDER_A)
    available = await store.filter_providers({PROVIDER_A})
    assert PROVIDER_A in available

    picked = await store.dequeue_next({PROVIDER_A})
    assert picked is not None
    assert picked.job_id == job_a.job_id


# ---------------------------------------------------------------------------
# Quota row appears in list_unavailable_quotas only for providers that are
# actually marked unavailable.
# ---------------------------------------------------------------------------

async def test_list_unavailable_quotas_filters_correctly(store):
    """Underlies GET /api/quota's only-unavailable shape."""
    # Mark A unavailable; B not touched (healthy by default — no row).
    await store.set_provider_unavailable(
        PROVIDER_A, reset_at=now_aware() + timedelta(hours=1),
    )

    rows = await store.list_unavailable_quotas()
    providers = {r.provider for r in rows}
    assert PROVIDER_A in providers
    assert PROVIDER_B not in providers

    # Make A available — row disappears from the list.
    await store.set_provider_available(PROVIDER_A)
    rows = await store.list_unavailable_quotas()
    assert all(r.provider != PROVIDER_A for r in rows)

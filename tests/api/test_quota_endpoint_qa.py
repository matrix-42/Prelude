"""Phase A backend — GET /api/quota — SCHEDULER_UI_TEST_PLAN.md §3.

All six tests are `@pytest.mark.skip` pending `GET /api/quota` impl.
The endpoint is the data source for the QuotaBanner UI component
(see SCHEDULER_UI.md §6 cross-cutting components, §8 item 1).

Open contract question recorded in `docs/QA_HANDOFF.md`:
  UI-Q1 — should the response be an array of only-unavailable providers,
  or all providers with an `available` flag? (Default if not answered:
  only-unavailable; matches the banner's "show when any unhealthy" model.)
"""
from __future__ import annotations

import pytest

from api.job_model import (
    JobType,
    Priority,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import JobStore
from datetime import timedelta


pytestmark = pytest.mark.api


PROVIDER = "claude-code-subscription"
PROVIDER_B = "fake-second-provider"
SKIP_REASON = (
    "awaiting GET /api/quota — see docs/SCHEDULER_UI.md §8 item 1 + "
    "docs/QA_HANDOFF.md open contract question UI-Q1"
)


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# A1
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=SKIP_REASON)
async def test_quota_returns_empty_when_all_providers_healthy(client, app, store):
    """All providers healthy → response represents 'no banners needed'.

    Exact shape pinned once IMPL ships endpoint. If 'array of only-unavailable'
    is chosen: expect `[]`. If 'all providers with available flag' is chosen:
    expect every entry has `available=true`.
    """
    app.state.store = store
    resp = await client.get("/api/quota")
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list)
    # Either: empty list (only-unavailable shape) OR every entry available=True.
    assert all(row.get("available") is True for row in body) or body == []


# ---------------------------------------------------------------------------
# A2
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=SKIP_REASON)
async def test_quota_lists_unavailable_providers(client, app, store):
    """A provider marked unavailable shows up with `available=false` and
    an ISO `reset_at`."""
    app.state.store = store
    reset_at = now_aware() + timedelta(hours=1)
    await store.set_provider_unavailable(PROVIDER, reset_at=reset_at)

    resp = await client.get("/api/quota")
    assert resp.status_code == 200
    body = resp.json()
    target = next((r for r in body if r["provider"] == PROVIDER), None)
    assert target is not None
    assert target["available"] is False
    assert target["reset_at"] is not None


# ---------------------------------------------------------------------------
# A3
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=SKIP_REASON)
async def test_quota_includes_reset_at_in_iso8601(client, app, store):
    """`reset_at` parses cleanly with `datetime.fromisoformat` — the
    QuotaBanner countdown component depends on this.
    """
    from datetime import datetime as _dt
    app.state.store = store
    reset_at = now_aware() + timedelta(hours=1)
    await store.set_provider_unavailable(PROVIDER, reset_at=reset_at)

    body = (await client.get("/api/quota")).json()
    target = next(r for r in body if r["provider"] == PROVIDER)
    parsed = _dt.fromisoformat(target["reset_at"])
    assert parsed.tzinfo is not None  # must be timezone-aware


# ---------------------------------------------------------------------------
# A4
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=SKIP_REASON)
async def test_quota_clears_after_set_provider_available(client, app, store):
    """After `set_provider_available`, the row either disappears
    (only-unavailable shape) or flips to `available=true`.
    """
    app.state.store = store
    reset_at = now_aware() + timedelta(hours=1)
    await store.set_provider_unavailable(PROVIDER, reset_at=reset_at)

    # Sanity: row present before clear.
    body = (await client.get("/api/quota")).json()
    assert any(r["provider"] == PROVIDER and not r["available"] for r in body)

    await store.set_provider_available(PROVIDER)

    body = (await client.get("/api/quota")).json()
    target = next((r for r in body if r["provider"] == PROVIDER), None)
    # Either disappeared (preferred shape) or flipped to available=True.
    assert target is None or target["available"] is True


# ---------------------------------------------------------------------------
# A5
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=SKIP_REASON)
async def test_quota_unauthenticated_response_shape(client, app, store):
    """SCHEDULER_UI.md §11 'Auth and per-user scoping' is out of scope for
    v1. The endpoint must return the same shape regardless of auth state.
    Verifies the contract that quota visibility is not auth-gated in v1.
    """
    app.state.store = store
    # No auth headers; should still 200 with the documented shape.
    resp = await client.get("/api/quota")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


# ---------------------------------------------------------------------------
# A6
# ---------------------------------------------------------------------------

@pytest.mark.skip(reason=SKIP_REASON)
async def test_quota_endpoint_does_not_require_db_writes(client, app, store):
    """GET should be pure-read. A regression that adds an upsert to the GET
    path would silently slow polling and risk a write-amplification bug.

    Implementation defense: count rows in `quota_state` before and after the
    GET; the count must not change.
    """
    app.state.store = store

    def count_quota_rows():
        with store._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM quota_state").fetchone()[0]

    before = count_quota_rows()
    await client.get("/api/quota")
    after = count_quota_rows()
    assert before == after, (
        "GET /api/quota wrote to quota_state — endpoint must be read-only"
    )

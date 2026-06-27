"""GET /api/audit — shape, _diag_gate, repo_key validation (§4.4)."""
from __future__ import annotations

import pytest

from api.job_store import JobStore

pytestmark = pytest.mark.api


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def test_audit_endpoint_returns_entries(client, app, store):
    app.state.store = store
    await store.record_audit(action="wiki.generate", actor_kind="api",
                             actor="1.2.3.4", detail={"tier": "large"})
    r = await client.get("/api/audit")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 1
    assert body["entries"][0]["action"] == "wiki.generate"
    assert body["entries"][0]["detail"] == {"tier": "large"}
    assert body["next_before_id"] is None


async def test_audit_endpoint_open_without_token(client, app, store):
    app.state.store = store
    r = await client.get("/api/audit")
    assert r.status_code == 200


async def test_audit_endpoint_gated_when_token_set(client, app, store, monkeypatch):
    app.state.store = store
    monkeypatch.setenv("PRELUDE_DIAG_TOKEN", "sekret")
    # No header → 403.
    r = await client.get("/api/audit")
    assert r.status_code == 403
    # Correct header → 200.
    r2 = await client.get("/api/audit", headers={"X-Prelude-Diag-Token": "sekret"})
    assert r2.status_code == 200


async def test_audit_endpoint_falls_back_to_conflict_token(client, app, store, monkeypatch):
    app.state.store = store
    monkeypatch.delenv("PRELUDE_DIAG_TOKEN", raising=False)
    monkeypatch.setenv("PRELUDE_CONFLICT_TOKEN", "ctok")
    r = await client.get("/api/audit")
    assert r.status_code == 403
    r2 = await client.get("/api/audit", headers={"X-Prelude-Diag-Token": "ctok"})
    assert r2.status_code == 200


async def test_audit_endpoint_rejects_4part_repo_key(client, app, store):
    app.state.store = store
    r = await client.get("/api/audit", params={"repo_key": "github__o__r__en"})
    assert r.status_code == 400


async def test_audit_endpoint_pagination_cursor(client, app, store):
    app.state.store = store
    for i in range(3):
        await store.record_audit(action=f"a{i}", actor_kind="system")
    r = await client.get("/api/audit", params={"limit": 2})
    body = r.json()
    assert body["count"] == 2
    assert body["next_before_id"] is not None

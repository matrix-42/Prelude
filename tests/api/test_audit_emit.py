"""Mutating endpoints emit one audit row, with secrets redacted (§3.2/§4.3)."""
from __future__ import annotations

import json

import pytest

from api.job_model import make_repo_key
from api.job_store import JobStore

pytestmark = pytest.mark.api


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def test_auto_correction_toggle_emits(client, app, store):
    app.state.store = store
    r = await client.put("/api/settings/auto-correction", json={"enabled": False})
    assert r.status_code == 200, r.text
    rows = await store.list_audit(action="auto_correction.toggle")
    assert len(rows) == 1
    assert rows[0]["detail"]["enabled"] is False
    assert rows[0]["actor_kind"] == "api"


async def test_secret_store_emits_without_value(client, app, store, monkeypatch):
    """secret.store records the action + name only — NEVER the token value."""
    app.state.store = store
    from api import secret_store
    monkeypatch.setattr(secret_store, "is_enabled", lambda: True)
    monkeypatch.setattr(secret_store, "encrypt", lambda v: b"ciphertext")

    key = make_repo_key("github", "o", "r", "en", "main")
    r = await client.put("/api/secrets/token",
                         json={"repo_key": key, "token": "ghp_SUPERSECRET"})
    assert r.status_code == 200, r.text

    rows = await store.list_audit(action="secret.store")
    assert len(rows) == 1
    assert rows[0]["target"] == "token"
    assert rows[0]["repo_key"] == key
    # The token value must not appear anywhere in the persisted row.
    assert "ghp_SUPERSECRET" not in json.dumps(rows[0])


async def test_secret_delete_emits(client, app, store):
    app.state.store = store
    key = make_repo_key("github", "o", "r", "en", "main")
    r = await client.delete("/api/secrets/token", params={"repo_key": key})
    assert r.status_code == 200
    rows = await store.list_audit(action="secret.delete")
    assert len(rows) == 1
    assert rows[0]["repo_key"] == key


async def test_actor_uses_forwarded_ip(client, app, store):
    app.state.store = store
    await client.put("/api/settings/auto-correction", json={"enabled": True},
                     headers={"X-Forwarded-For": "9.9.9.9, 10.0.0.1"})
    rows = await store.list_audit(action="auto_correction.toggle")
    assert rows[0]["actor"] == "9.9.9.9"

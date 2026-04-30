"""[NOW] auth endpoints — TEST_COVERAGE.md §3.1.

`/auth/status` and `/auth/validate` are gated by env vars
PRELUDE_AUTH_MODE and PRELUDE_AUTH_CODE.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_auth_status_default_unauthenticated(client):
    """Default config (no PRELUDE_AUTH_MODE set) returns auth_required=False."""
    resp = await client.get("/auth/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"auth_required": False}


async def test_auth_status_when_enabled(client, monkeypatch):
    """When PRELUDE_AUTH_MODE=True at module load, auth_required=True.

    Note: api.config reads env at import time, so monkeypatch alone is not
    enough — we patch the resolved value directly.
    """
    from api import config, api as api_module
    monkeypatch.setattr(api_module, "WIKI_AUTH_MODE", True)
    resp = await client.get("/auth/status")
    assert resp.json() == {"auth_required": True}


async def test_auth_validate_correct_code_returns_success(client, monkeypatch):
    from api import api as api_module
    monkeypatch.setattr(api_module, "WIKI_AUTH_CODE", "secret-code-42")
    resp = await client.post("/auth/validate", json={"code": "secret-code-42"})
    assert resp.status_code == 200
    assert resp.json() == {"success": True}


async def test_auth_validate_wrong_code_returns_failure(client, monkeypatch):
    from api import api as api_module
    monkeypatch.setattr(api_module, "WIKI_AUTH_CODE", "secret-code-42")
    resp = await client.post("/auth/validate", json={"code": "wrong-code"})
    assert resp.status_code == 200
    assert resp.json() == {"success": False}


async def test_auth_validate_missing_body_returns_422(client):
    resp = await client.post("/auth/validate", json={})
    assert resp.status_code == 422

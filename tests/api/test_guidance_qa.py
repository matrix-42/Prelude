"""[NOW] /api/wiki/guidance — TEST_COVERAGE.md §3.3.

Guidance is a per-repo plain-text override that gets baked into the
generation prompt. GET/POST round-trip + size-limit rejection.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


REPO_PARAMS = {"owner": "alice", "repo": "myrepo", "repo_type": "local"}


async def test_get_guidance_returns_empty_when_unset(client):
    resp = await client.get("/api/wiki/guidance", params=REPO_PARAMS)
    assert resp.status_code == 200
    body = resp.json()
    assert body["text"] == ""
    assert body["exists"] is False
    assert "path" in body


async def test_post_guidance_persists_and_round_trips(client):
    save = await client.post(
        "/api/wiki/guidance",
        json={**REPO_PARAMS, "text": "Focus on the authentication flows."},
    )
    assert save.status_code == 200, save.text
    assert save.json()["status"] == "saved"

    fetched = await client.get("/api/wiki/guidance", params=REPO_PARAMS)
    assert fetched.json()["text"] == "Focus on the authentication flows."
    assert fetched.json()["exists"] is True


async def test_post_guidance_rejects_oversize(client):
    """MAX_GUIDANCE_BYTES is enforced by the endpoint."""
    from api.wiki_guidance import MAX_GUIDANCE_BYTES
    too_big = "x" * (MAX_GUIDANCE_BYTES + 1)
    resp = await client.post(
        "/api/wiki/guidance",
        json={**REPO_PARAMS, "text": too_big},
    )
    assert resp.status_code == 400
    assert "exceeds" in resp.json()["detail"].lower()


async def test_post_guidance_missing_required_field_returns_422(client):
    resp = await client.post("/api/wiki/guidance", json={"text": "x"})
    assert resp.status_code == 422


async def test_get_guidance_missing_required_query_returns_422(client):
    resp = await client.get("/api/wiki/guidance", params={"owner": "alice"})
    assert resp.status_code == 422

"""[NOW] misc surface — TEST_COVERAGE.md §3.7.

`/lang/config`, `/health`, `/` (route catalogue).
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


async def test_lang_config_returns_supported_languages(client):
    resp = await client.get("/lang/config")
    assert resp.status_code == 200
    body = resp.json()
    assert "supported_languages" in body
    assert "default" in body
    assert isinstance(body["supported_languages"], dict)


async def test_health_returns_healthy_status(client):
    resp = await client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["service"] == "prelude-api"
    assert "timestamp" in body  # ISO timestamp


async def test_root_returns_endpoint_catalogue(client):
    """Root returns `{message, version, endpoints}` where endpoints is a
    dict-of-categories built from the FastAPI route table.
    """
    resp = await client.get("/")
    assert resp.status_code == 200
    body = resp.json()
    assert "message" in body
    assert "version" in body
    assert "endpoints" in body
    # endpoints is grouped by first path segment.
    endpoints = body["endpoints"]
    assert isinstance(endpoints, dict)
    has_api_group = any("api" in k.lower() for k in endpoints.keys())
    assert has_api_group, (
        f"endpoints catalogue did not include 'api' group: {list(endpoints.keys())}"
    )

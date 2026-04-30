"""IMPL-side smoke tests for GET /api/cron/preview.

Owns the contract that the CronInput component depends on:
- valid expressions return 200 with {valid: true, next_fire, ...}
- invalid expressions return 200 (NOT 422) with {valid: false, error}
- next_fire is in the future, ISO 8601, includes a tz offset
- description is human-readable for common patterns

QA's `tests/api/test_cron_preview_qa.py` (slice fecb3d4) covers
broader cases. This file pins the basics.
"""
from __future__ import annotations

import datetime as dt

import pytest


pytestmark = pytest.mark.api


async def test_valid_daily_expression_returns_valid_true(client):
    resp = await client.get("/api/cron/preview", params={"cron": "0 2 * * *"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is True
    # next_fire must be ISO 8601 with offset (timezone-aware boundary).
    parsed = dt.datetime.fromisoformat(body["next_fire"])
    assert parsed.tzinfo is not None
    # And in the future.
    assert body["next_fire_in_seconds"] >= 0
    assert "every day at 02:00" in body["description"].lower()


async def test_invalid_expression_returns_200_with_valid_false(client):
    resp = await client.get("/api/cron/preview", params={"cron": "not a cron"})
    # Validator-as-a-service contract: 200, not 422 — the typed-and-still-
    # typing UX would flash error toasts otherwise.
    assert resp.status_code == 200
    body = resp.json()
    assert body["valid"] is False
    assert isinstance(body.get("error"), str)
    assert body["error"]


async def test_weekly_expression_describes_day_name(client):
    # 0 1 * * 0 = Sundays at 01:00.
    resp = await client.get("/api/cron/preview", params={"cron": "0 1 * * 0"})
    body = resp.json()
    assert body["valid"] is True
    assert "sunday" in body["description"].lower()


async def test_every_n_minutes_expression_describes_interval(client):
    resp = await client.get("/api/cron/preview", params={"cron": "*/15 * * * *"})
    body = resp.json()
    assert body["valid"] is True
    assert "15 minutes" in body["description"]


async def test_unknown_pattern_falls_back_to_raw_expression(client):
    """The description helper only matches common shapes; for an
    obscure-but-valid expression we echo the raw input rather than
    fabricating a misleading summary."""
    resp = await client.get("/api/cron/preview",
                            params={"cron": "30 14 1,15 * 1-5"})
    body = resp.json()
    assert body["valid"] is True
    assert body["description"] == "30 14 1,15 * 1-5"


async def test_missing_cron_query_param_returns_422(client):
    """Required-param contract — FastAPI's standard 422."""
    resp = await client.get("/api/cron/preview")
    assert resp.status_code == 422

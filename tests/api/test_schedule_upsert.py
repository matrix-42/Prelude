"""Regression: PUT /api/schedules/{type}/{repo} must create-on-missing.

Bug history (user-reported, 2026-04-29): "can't enable auto update"
because PUT was returning 404 when no schedule row existed yet.
AutoUpdateCard's "Enable auto-update" click is by definition the
first PUT for a (job_type, repo_key) — the row doesn't exist yet.

Fix: PUT now has upsert semantics. Missing target + cron supplied →
create with that cron. Missing target + no cron supplied → create
with a staggered auto-assigned cron (hash of repo_key → deterministic
daily time in 1am–5am window). The old 400 is no longer returned.
"""
from __future__ import annotations

import httpx
import pytest

from api.job_model import JobType, make_repo_key


pytestmark = pytest.mark.integration


# Phase 4 E (no backward compat): PUT /api/schedules requires 5-part.
REPO_KEY = make_repo_key("local", "alice", "myrepo", "en", "main")


@pytest.fixture
async def lifespan_client(monkeypatch):
    import api.job_executor as je
    monkeypatch.setattr(je, "DEQUEUE_IDLE_SLEEP_SECONDS", 0.02)
    from api.api import app
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        async with app.router.lifespan_context(app):
            yield {"client": c, "app": app}


async def test_put_creates_when_no_schedule_exists(lifespan_client):
    client = lifespan_client["client"]
    # No schedule pre-seeded.
    resp = await client.put(
        f"/api/schedules/STALE_UPDATE/{REPO_KEY}",
        json={"cron": "0 2 * * *", "enabled": True},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "created"

    # Verify the row landed in the store.
    listed = (await client.get("/api/schedules")).json()
    matches = [s for s in listed
               if s["job_type"] == "STALE_UPDATE" and s["repo_key"] == REPO_KEY]
    assert len(matches) == 1
    assert matches[0]["cron"] == "0 2 * * *"
    assert matches[0]["enabled"] is True


async def test_put_updates_existing_schedule(lifespan_client):
    """Non-upsert path still works: an existing schedule can be PUT-edited."""
    client = lifespan_client["client"]
    # Seed via first PUT.
    await client.put(
        f"/api/schedules/STALE_UPDATE/{REPO_KEY}",
        json={"cron": "0 2 * * *", "enabled": True},
    )
    # Update.
    resp = await client.put(
        f"/api/schedules/STALE_UPDATE/{REPO_KEY}",
        json={"cron": "0 3 * * *", "enabled": False},
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "updated"

    listed = (await client.get("/api/schedules")).json()
    matches = [s for s in listed
               if s["job_type"] == "STALE_UPDATE" and s["repo_key"] == REPO_KEY]
    assert matches[0]["cron"] == "0 3 * * *"
    assert matches[0]["enabled"] is False


async def test_put_no_cron_auto_assigns_staggered_cron(lifespan_client):
    """No cron supplied → auto-assign a staggered daily cron (1am–5am window)."""
    from api.job_store import staggered_cron_for_key
    client = lifespan_client["client"]
    resp = await client.put(
        f"/api/schedules/STALE_UPDATE/{REPO_KEY}",
        json={"enabled": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "created"
    assert body["auto_assigned"] is True
    # Verify the assigned cron matches the deterministic hash.
    expected_cron = staggered_cron_for_key(REPO_KEY)
    assert body["cron"] == expected_cron

    listed = (await client.get("/api/schedules")).json()
    matches = [s for s in listed
               if s["job_type"] == "STALE_UPDATE" and s["repo_key"] == REPO_KEY]
    assert len(matches) == 1
    assert matches[0]["cron"] == expected_cron
    assert matches[0]["enabled"] is True


async def test_put_invalid_cron_returns_422_even_on_create(lifespan_client):
    """The cron-validation contract (commit d130a16) holds for the
    create path too — invalid cron rejects before the row is written."""
    client = lifespan_client["client"]
    resp = await client.put(
        f"/api/schedules/STALE_UPDATE/{REPO_KEY}",
        json={"cron": "not a cron", "enabled": True},
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "invalid_cron"

    # Verify nothing was created — failed validation must not leave
    # a row behind.
    listed = (await client.get("/api/schedules")).json()
    matches = [s for s in listed
               if s["job_type"] == "STALE_UPDATE" and s["repo_key"] == REPO_KEY]
    assert matches == []


async def test_put_unknown_job_type_returns_400(lifespan_client):
    client = lifespan_client["client"]
    resp = await client.put(
        f"/api/schedules/MADE_UP/{REPO_KEY}",
        json={"cron": "0 2 * * *", "enabled": True},
    )
    assert resp.status_code == 400

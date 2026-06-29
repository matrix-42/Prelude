"""Audit store layer + helper (docs/AUDIT_LOG_DESIGN.md §3-§4).

record_audit/list_audit round-trip + filters + keyset pagination; the
recursive redactor; record() never raising.
"""
from __future__ import annotations

import asyncio

import pytest

from api import audit
from api.job_store import JobStore

pytestmark = pytest.mark.unit


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


async def test_record_and_list_round_trip(store):
    await store.record_audit(action="wiki.generate", actor_kind="api",
                             actor="1.2.3.4", repo_key=None,
                             detail={"tier": "large"})
    rows = await store.list_audit()
    assert len(rows) == 1
    r = rows[0]
    assert r["action"] == "wiki.generate"
    assert r["actor_kind"] == "api"
    assert r["actor"] == "1.2.3.4"
    assert r["detail"] == {"tier": "large"}
    assert r["outcome"] == "ok"


async def test_list_filters(store):
    await store.record_audit(action="wiki.generate", actor_kind="api",
                             repo_key="github__o__r__b-deadbeef__en")
    await store.record_audit(action="secret.store", actor_kind="api",
                             repo_key="github__o__r__b-deadbeef__en")
    await store.record_audit(action="wiki.generate", actor_kind="api",
                             repo_key="github__o__r2__b-cafef00d__en")

    by_action = await store.list_audit(action="secret.store")
    assert len(by_action) == 1 and by_action[0]["action"] == "secret.store"

    by_repo = await store.list_audit(repo_key="github__o__r2__b-cafef00d__en")
    assert len(by_repo) == 1


async def test_keyset_pagination(store):
    for i in range(5):
        await store.record_audit(action=f"a{i}", actor_kind="system")
    page1 = await store.list_audit(limit=2)
    assert len(page1) == 2
    # newest first → ids descending
    assert page1[0]["id"] > page1[1]["id"]
    page2 = await store.list_audit(limit=2, before_id=page1[-1]["id"])
    assert len(page2) == 2
    assert page2[0]["id"] < page1[-1]["id"]


def test_redact_recursive():
    out = audit.redact({
        "tier": "large",
        "github_token": "ghp_x",
        "nested": {"access_key": "AKIA", "ok": 1},
        "list": [{"apiKey": "k"}, "plain"],
        "Authorization": "Bearer z",
    })
    assert out["tier"] == "large"
    assert out["github_token"] == "***REDACTED***"
    assert out["nested"]["access_key"] == "***REDACTED***"
    assert out["nested"]["ok"] == 1
    assert out["list"][0]["apiKey"] == "***REDACTED***"
    assert out["list"][1] == "plain"
    assert out["Authorization"] == "***REDACTED***"


async def test_record_never_raises_on_store_failure():
    class Boom:
        async def record_audit(self, **_):
            raise RuntimeError("db down")
    # Must not propagate — the user's action must never fail on audit.
    await audit.record(Boom(), action="wiki.generate", detail={"x": 1})


async def test_record_applies_redaction(store):
    await audit.record(store, action="job.trigger", actor_kind="api",
                       detail={"ok": 1, "secret_token": "leak-me"})
    rows = await store.list_audit()
    assert rows[0]["detail"]["ok"] == 1
    assert rows[0]["detail"]["secret_token"] == "***REDACTED***"
    assert "leak-me" not in str(rows[0]["detail"])

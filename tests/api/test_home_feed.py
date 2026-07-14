"""GET /api/home/feed — the U16 positive-only Home projection.

Contract (codex round-2 consult, docs/TODO_REDESIGN.md D1):
- UNGATED (no diag token) — but only whitelisted POSITIVE event kinds are
  projected, with safe fields only (kind/repo_key/at/count). Failure and
  neutral observation events never appear.
- recent_questions = served FAQ clusters across ALL contexts, ordered by
  last_seen DESC, capped at 5 — question text + answer page id only.
- Every section fails open to empty (fresh deploy has neither store).
"""
from __future__ import annotations

import sqlite3

import pytest

from api import analytics

pytestmark = pytest.mark.api

RK = "github__octo__demo__b-cafe__en"


async def test_feed_empty_stores_ok(client):
    resp = await client.get("/api/home/feed")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["news"] == []
    assert body["recent_questions"] == []
    assert body["window_days"] == 30


async def test_feed_projects_only_positive_whitelisted_kinds(client):
    # Positive events → projected; failure/neutral events → NEVER.
    await analytics.record(event_type=analytics.E.STALE_COMPLETED,
                           source="worker", repo_key=RK, count_value=3)
    await analytics.record(event_type=analytics.E.GENERATION_COMPLETED,
                           source="worker", repo_key=RK)
    await analytics.record(event_type=analytics.E.STALE_FAILED,
                           source="worker", repo_key=RK)
    await analytics.record(event_type=analytics.E.GENERATION_FAILED,
                           source="worker", repo_key=RK)
    await analytics.record(event_type=analytics.E.SOURCE_CHANGES_OBSERVED,
                           source="worker", repo_key=RK)

    resp = await client.get("/api/home/feed")
    body = resp.json()
    kinds = [n["kind"] for n in body["news"]]
    assert "context_refreshed" in kinds
    assert "context_generated" in kinds
    # Negative/neutral kinds are not even representable in the response.
    joined = str(body)
    assert "failed" not in joined.lower()
    assert "observed" not in joined.lower()
    # Safe projection: exactly these fields per item, nothing else.
    for n in body["news"]:
        assert set(n.keys()) == {"kind", "repo_key", "at", "count"}
    refreshed = next(n for n in body["news"] if n["kind"] == "context_refreshed")
    assert refreshed["repo_key"] == RK
    assert refreshed["count"] == 3


async def test_feed_never_leaks_detail_or_actor_identity(client):
    await analytics.record(event_type=analytics.E.PACKAGE_DOWNLOADED,
                           source="api", repo_key=RK,
                           detail={"secret_path": "/Users/x/.token"})
    resp = await client.get("/api/home/feed")
    body_text = resp.text
    assert "secret_path" not in body_text
    assert "/Users/" not in body_text
    kinds = [n["kind"] for n in resp.json()["news"]]
    assert "skill_downloaded" in kinds


async def test_feed_recent_questions_recency_ordered_capped(client, tmp_path,
                                                            monkeypatch):
    db = tmp_path / "faq.db"
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", str(db))
    # Create the schema through the store, then seed 7 served clusters with
    # ascending last_seen directly (the write API is the intake pipeline's;
    # the feed only READS).
    from api.faq_store import FAQStore
    FAQStore()  # instantiation creates the schema
    conn = sqlite3.connect(str(db))
    for i in range(7):
        ts = f"2026-07-{i + 1:02d}T00:00:00Z"
        conn.execute(
            "INSERT INTO clusters (id, repo_key, slug, canonical, status,"
            " first_seen, last_seen, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'served', ?, ?, ?, ?)",
            (f"h-{i}", RK, f"q-{i}", f"Question {i}?", ts, ts, ts, ts))
    conn.commit()
    conn.close()

    resp = await client.get("/api/home/feed")
    qs = resp.json()["recent_questions"]
    assert len(qs) == 5
    assert [q["question"] for q in qs] == [f"Question {i}?" for i in (6, 5, 4, 3, 2)]
    for q in qs:
        assert set(q.keys()) == {"repo_key", "question", "last_asked_at", "page_id"}

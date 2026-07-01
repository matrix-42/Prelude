"""API tests for the analytics intake endpoints (docs/STATISTICS_SPEC.md §2).

POST /api/analytics/interactions/start | /{id}/events | /{id}/finish.
Open-with-caps intake: no token; disabled switch → 503; per-IP rate cap → 429;
request cap → 413; contract violations → 422/409; storage is exercised through
the real AnalyticsStore against the conftest-isolated analytics.db.
"""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.api


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """The intake rate limiter is module-global (per-IP fixed window) — clear
    it so tests can't starve each other's budget."""
    import api.api as api_mod
    api_mod._analytics_rate.clear()
    yield
    api_mod._analytics_rate.clear()


def _identity(**over):
    base = {
        "repo_key": "github__o__r__b-deadbeef__en",
        "repo_name": "r", "branch": "main",
        "installation_id": "inst-api-1", "actor_id": "actor-api-1",
        "git_name": "Jane", "git_email": "jane@x.com",
        "session_id": "sess-api-1", "session_provenance": "best_effort_local",
        "skill_version": "2.0.0",
    }
    base.update(over)
    return base


def _start_body(iid, **over):
    body = {
        "event_id": str(uuid.uuid4()),
        "interaction_id": iid,
        "occurred_at": "2026-07-01T10:00:00Z",
        "identity": _identity(),
        "question": "How does login work?",
    }
    body.update(over)
    return body


def _event_body(etype, detail=None, **over):
    body = {
        "event_id": str(uuid.uuid4()),
        "event_type": etype,
        "occurred_at": "2026-07-01T10:01:00Z",
        "identity": _identity(),
        "detail": detail or {},
    }
    body.update(over)
    return body


async def test_start_events_finish_happy_path(client):
    iid = f"itx-{uuid.uuid4()}"
    r = await client.post("/api/analytics/interactions/start",
                          json=_start_body(iid))
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["interaction_id"] == iid
    assert j["limits"]["answer_chars"] == 2000

    r = await client.post(f"/api/analytics/interactions/{iid}/events", json={
        "events": [
            _event_body("sync.finished", {"sync_outcome": "refreshed"}),
            _event_body("context.used", {"page_ids": ["p1"]}),
        ]})
    assert r.status_code == 202, r.text

    r = await client.post(f"/api/analytics/interactions/{iid}/finish", json={
        "event_id": str(uuid.uuid4()),
        "occurred_at": "2026-07-01T10:05:00Z",
        "identity": _identity(),
        "outcome": "completed",
        "final_answer": "It uses OAuth.",
    })
    assert r.status_code == 202, r.text


async def test_duplicate_start_200_conflicting_409(client):
    iid = f"itx-{uuid.uuid4()}"
    body = _start_body(iid)
    assert (await client.post("/api/analytics/interactions/start",
                              json=body)).status_code == 201
    r = await client.post("/api/analytics/interactions/start", json=body)
    assert r.status_code == 200 and r.json()["duplicate"] is True
    r = await client.post("/api/analytics/interactions/start",
                          json=_start_body(iid, question="different?"))
    assert r.status_code == 409


async def test_single_event_object_and_all_dup_200(client):
    iid = f"itx-{uuid.uuid4()}"
    ev = _event_body("search.performed", {"query": "q", "result_count": 0})
    r = await client.post(f"/api/analytics/interactions/{iid}/events", json=ev)
    assert r.status_code == 202          # unknown interaction accepted (placeholder)
    r = await client.post(f"/api/analytics/interactions/{iid}/events", json=ev)
    assert r.status_code == 200          # identical retry → all-duplicate
    assert r.json()["results"][0]["duplicate"] is True


async def test_malformed_batch_422_nothing_ingested(client):
    iid = f"itx-{uuid.uuid4()}"
    good = _event_body("context.used", {"page_ids": ["p1"]})
    bad = _event_body("interaction.started")  # not allowed via /events
    r = await client.post(f"/api/analytics/interactions/{iid}/events",
                          json={"events": [good, bad]})
    assert r.status_code == 422
    # retry of the good event alone must be NEW (nothing was ingested above)
    r = await client.post(f"/api/analytics/interactions/{iid}/events", json=good)
    assert r.status_code == 202
    assert r.json()["results"][0]["duplicate"] is False


async def test_finish_semantic_dup_and_conflict(client):
    iid = f"itx-{uuid.uuid4()}"
    await client.post("/api/analytics/interactions/start", json=_start_body(iid))
    fin = {"event_id": str(uuid.uuid4()), "identity": _identity(),
           "outcome": "completed", "final_answer": "A"}
    assert (await client.post(f"/api/analytics/interactions/{iid}/finish",
                              json=fin)).status_code == 202
    fin2 = {**fin, "event_id": str(uuid.uuid4())}
    r = await client.post(f"/api/analytics/interactions/{iid}/finish", json=fin2)
    assert r.status_code == 200 and r.json()["duplicate"] is True
    fin3 = {**fin, "event_id": str(uuid.uuid4()), "outcome": "failed"}
    assert (await client.post(f"/api/analytics/interactions/{iid}/finish",
                              json=fin3)).status_code == 409


async def test_answer_over_cap_422(client, monkeypatch):
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_ANSWER_CHARS", "10")
    iid = f"itx-{uuid.uuid4()}"
    await client.post("/api/analytics/interactions/start", json=_start_body(iid))
    r = await client.post(f"/api/analytics/interactions/{iid}/finish", json={
        "event_id": str(uuid.uuid4()), "identity": _identity(),
        "outcome": "completed", "final_answer": "x" * 11})
    assert r.status_code == 422


async def test_request_cap_413(client, monkeypatch):
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_REQUEST_BYTES", "200")
    r = await client.post("/api/analytics/interactions/start",
                          json=_start_body("itx-big"))
    assert r.status_code == 413


async def test_disabled_intake_503(client, monkeypatch):
    monkeypatch.setenv("PRELUDE_ANALYTICS_INTAKE_DISABLED", "1")
    r = await client.post("/api/analytics/interactions/start",
                          json=_start_body("itx-off"))
    assert r.status_code == 503


async def test_rate_limit_429_with_retry_after(client, monkeypatch):
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_EVENTS_PER_MINUTE", "2")
    for _ in range(2):
        await client.post("/api/analytics/interactions/start",
                          json=_start_body(f"itx-{uuid.uuid4()}"))
    r = await client.post("/api/analytics/interactions/start",
                          json=_start_body(f"itx-{uuid.uuid4()}"))
    assert r.status_code == 429
    assert r.headers.get("retry-after") == "60"


async def test_rate_limit_counts_events_not_requests(client, monkeypatch):
    """Codex review #7: a batch charges its event COUNT against the budget."""
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_EVENTS_PER_MINUTE", "3")
    iid = f"itx-{uuid.uuid4()}"
    batch = {"events": [
        _event_body("search.performed", {"query": "a", "result_count": 0}),
        _event_body("search.performed", {"query": "b", "result_count": 0}),
    ]}
    r = await client.post(f"/api/analytics/interactions/{iid}/events",
                          json=batch)
    assert r.status_code == 202                  # 2 of 3 spent
    batch2 = {"events": [
        _event_body("search.performed", {"query": "c", "result_count": 0}),
        _event_body("search.performed", {"query": "d", "result_count": 0}),
    ]}
    r = await client.post(f"/api/analytics/interactions/{iid}/events",
                          json=batch2)
    assert r.status_code == 429                  # 2+2 > 3


async def test_non_json_body_422(client):
    r = await client.post("/api/analytics/interactions/start",
                          content=b"not json",
                          headers={"content-type": "application/json"})
    assert r.status_code == 422


async def test_active_interaction_cap_429(client, monkeypatch):
    monkeypatch.setenv(
        "PRELUDE_ANALYTICS_MAX_ACTIVE_INTERACTIONS_PER_INSTALLATION", "1")
    ident = _identity(installation_id=f"inst-{uuid.uuid4()}")
    b1 = _start_body(f"itx-{uuid.uuid4()}"); b1["identity"] = ident
    assert (await client.post("/api/analytics/interactions/start",
                              json=b1)).status_code == 201
    b2 = _start_body(f"itx-{uuid.uuid4()}"); b2["identity"] = ident
    r = await client.post("/api/analytics/interactions/start", json=b2)
    assert r.status_code == 429

"""Tests for the /api/stats/* read layer (docs/STATISTICS_SPEC.md §5/§6).

Seeds a realistic event mix through the REAL intake endpoints (skill-domain)
plus append_server_event (prelude-domain), then asserts the headline metric
semantics, timeseries bucketing, tab payloads, drill-downs, range validation,
and diag-token gating.
"""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.api


def _identity(**over):
    base = {
        "repo_key": "github__o__r__b-deadbeef__en",
        "repo_name": "r", "branch": "main",
        "installation_id": "inst-stats", "actor_id": "actor-stats",
        "git_name": "Jane", "git_email": "jane@x.com",
        "session_id": "sess-stats", "session_provenance": "best_effort_local",
        "skill_version": "2.0.0",
    }
    base.update(over)
    return base


async def _seed(client, app):
    """Two interactions + server-observed operational events."""
    # Interaction A: full happy path → context-assisted + successful sync.
    a = f"itx-{uuid.uuid4()}"
    r = await client.post("/api/analytics/interactions/start", json={
        "event_id": str(uuid.uuid4()), "interaction_id": a,
        "identity": _identity(), "question": "How does auth work?"})
    assert r.status_code == 201, r.text
    r = await client.post(f"/api/analytics/interactions/{a}/events", json={
        "events": [
            {"event_id": str(uuid.uuid4()), "event_type": "sync.finished",
             "identity": _identity(),
             "detail": {"sync_outcome": "refreshed", "pages_downloaded": 4}},
            {"event_id": str(uuid.uuid4()), "event_type": "context.used",
             "identity": _identity(), "detail": {"page_ids": ["p1", "p2"]}},
            {"event_id": str(uuid.uuid4()), "event_type": "search.performed",
             "identity": _identity(),
             "detail": {"query": "auth", "result_count": 0}},
        ]})
    assert r.status_code == 202, r.text
    r = await client.post(f"/api/analytics/interactions/{a}/finish", json={
        "event_id": str(uuid.uuid4()), "identity": _identity(),
        "outcome": "completed", "final_answer": "OAuth."})
    assert r.status_code == 202, r.text

    # Interaction B: started + PARTIAL sync only (still active, no question
    # answer; partial must NOT count as a successful sync).
    b = f"itx-{uuid.uuid4()}"
    await client.post("/api/analytics/interactions/start", json={
        "event_id": str(uuid.uuid4()), "interaction_id": b,
        "identity": _identity(), "question": "What about billing?"})
    await client.post(f"/api/analytics/interactions/{b}/events", json={
        "event_id": str(uuid.uuid4()), "event_type": "sync.finished",
        "identity": _identity(), "detail": {"sync_outcome": "partial"}})

    # Server-observed operational events (prelude domain).
    from api.api import _get_analytics_store
    store = _get_analytics_store()
    obs_key = "github__o__r__b-deadbeef__en:aaa:bbb"
    for _ in range(2):  # retried stale-update run → same observation_key
        await store.append_server_event({
            "event_type": "commits.observed", "source": "worker",
            "count_value": 5, "identity": _identity(),
            "detail": {"observation_key": obs_key}})
    await store.append_server_event({
        "event_type": "commits.incorporated", "source": "worker",
        "count_value": 5, "identity": _identity(),
        "detail": {"observation_key": obs_key}})
    await store.append_server_event({
        "event_type": "stale_update.completed", "source": "worker",
        "outcome": "updated", "identity": _identity()})
    await store.append_server_event({
        "event_type": "conflict.reported", "source": "api",
        "identity": _identity(), "detail": {"was_new": True}})
    await store.append_server_event({
        "event_type": "conflict.resolved", "source": "worker",
        "outcome": "resolved_fixed", "identity": _identity()})
    await store.append_server_event({
        "event_type": "wiki.page_delivered", "source": "api",
        "identity": _identity(), "page_id": "p1", "bytes_value": 1234})
    return a, b


async def test_headline_metric_semantics(client, app):
    a, b = await _seed(client, app)
    r = await client.get("/api/stats/headline")
    assert r.status_code == 200, r.text
    m = r.json()["metrics"]
    assert m["active_installations"] == 1
    assert m["active_actors"] == 1
    assert m["skill_interactions"] == 2
    assert m["successful_syncs"] == 1          # partial does NOT count
    assert m["context_assisted_interactions"] == 1
    assert m["questions_captured"] == 2
    assert m["commits_observed"] == 5          # retry deduped by observation_key
    assert m["commits_incorporated"] == 5
    assert m["stale_updates_completed"] == 1
    assert m["conflicts_reported"] == 1
    assert m["conflicts_resolved"] == 1
    assert "available_wikis" in m


async def test_timeseries_buckets_and_unknown_metric(client, app):
    await _seed(client, app)
    r = await client.get("/api/stats/timeseries?metrics=interactions&bucket=day")
    assert r.status_code == 200
    series = r.json()["series"]["interactions"]
    assert sum(p["count"] for p in series) == 2
    assert (await client.get(
        "/api/stats/timeseries?metrics=nope")).status_code == 422
    assert (await client.get(
        "/api/stats/timeseries?bucket=fortnight")).status_code == 422


async def test_tab_payloads(client, app):
    a, b = await _seed(client, app)
    d = (await client.get("/api/stats/delivery")).json()
    assert d["sync_outcomes"] == {"refreshed": 1, "partial": 1}
    assert d["deliveries"]["wiki.page_delivered"] == 1
    assert d["zero_result_searches"] == 1
    assert d["pages_used_total"] == 2

    q = (await client.get("/api/stats/quality")).json()
    assert q["interaction_statuses"]["completed"] == 1
    assert q["interaction_statuses"]["active"] == 1
    questions = [x["question"] for x in q["recent_questions"]]
    assert "How does auth work?" in questions and "What about billing?" in questions

    ad = (await client.get("/api/stats/adoption")).json()
    assert ad["actors"][0]["actor_id"] == "actor-stats"
    assert ad["actors"][0]["git_email"] == "jane@x.com"
    assert ad["skill_versions"][0]["v"] == "2.0.0"
    assert ad["repos"][0]["repo_key"] == "github__o__r__b-deadbeef__en"

    op = (await client.get("/api/stats/operations")).json()
    assert op["operations"]["stale_update.completed"]["updated"] == 1


async def test_interaction_list_and_detail_chain(client, app):
    a, b = await _seed(client, app)
    r = await client.get("/api/stats/interactions?status=completed")
    assert [x["interaction_id"] for x in r.json()["interactions"]] == [a]
    r = await client.get(f"/api/stats/interactions/{a}")
    assert r.status_code == 200
    types = [e["event_type"] for e in r.json()["events"]]
    assert types[0] == "interaction.started"
    assert types[-1] == "interaction.finished"
    assert (await client.get(
        "/api/stats/interactions/nope")).status_code == 404


async def test_raw_events_filter(client, app):
    a, b = await _seed(client, app)
    r = await client.get("/api/stats/events?event_type=sync.finished")
    assert {e["event_type"] for e in r.json()["events"]} == {"sync.finished"}
    assert len(r.json()["events"]) == 2


async def test_repos_endpoints(client, app):
    a, b = await _seed(client, app)
    key = "github__o__r__b-deadbeef__en"
    r = await client.get("/api/stats/repos")
    assert r.status_code == 200
    row = next(x for x in r.json()["repos"] if x["repo_key"] == key)
    assert row["interactions"] == 2
    assert row["successful_syncs"] == 1
    assert row["actors"] == 1
    r = await client.get(f"/api/stats/repos/{key}")
    assert r.status_code == 200
    counts = r.json()["event_counts"]
    assert counts["interaction.started"] == 2
    assert counts["sync.finished"] == 2


async def test_range_validation(client, app):
    assert (await client.get(
        "/api/stats/headline?from=2026-07-02T00:00:00Z&to=2026-07-01T00:00:00Z"
    )).status_code == 422
    assert (await client.get(
        "/api/stats/headline?from=2020-01-01T00:00:00Z&to=2026-07-01T00:00:00Z"
    )).status_code == 422
    assert (await client.get(
        "/api/stats/headline?from=banana")).status_code == 422


async def test_stats_reads_are_diag_gated(client, app, monkeypatch):
    monkeypatch.setenv("PRELUDE_DIAG_TOKEN", "sekrit")
    r = await client.get("/api/stats/headline")
    assert r.status_code == 403
    r = await client.get("/api/stats/headline",
                         headers={"X-Prelude-Diag-Token": "sekrit"})
    assert r.status_code == 200
    # Intake stays OPEN even when reads are gated.
    r = await client.post("/api/analytics/interactions/start", json={
        "event_id": str(uuid.uuid4()),
        "interaction_id": f"itx-{uuid.uuid4()}",
        "identity": _identity(), "question": "open?"})
    assert r.status_code == 201

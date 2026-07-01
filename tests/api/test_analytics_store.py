"""Unit tests for api/analytics_store.py — the analytics.db owner.

Covers the intake contract (docs/STATISTICS_SPEC.md §1): idempotency by
event_id, conflicting-reuse rejection, transactional batches, the interaction
projection lifecycle (start/events/finish, placeholders for out-of-order
delivery, incomplete sweep, rebuild), retention, and caps.
"""
from __future__ import annotations

import json
import uuid

import pytest

from api.analytics_store import (
    AnalyticsStore,
    DuplicateEventConflict,
    EventValidationError,
    InteractionConflict,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path):
    return AnalyticsStore(db_path=str(tmp_path / "analytics-test.db"))


def _identity(**over):
    base = {
        "repo_key": "github__o__r__b-deadbeef__en",
        "repo_name": "r", "repo_owner": "o", "branch": "main", "subfolder": "",
        "installation_id": "inst-1", "machine_id": "mach-1",
        "actor_id": "actor-1", "git_name": "Jane", "git_email": "jane@x.com",
        "session_id": "sess-1", "session_provenance": "best_effort_local",
        "skill_version": "2.0.0",
    }
    base.update(over)
    return base


def _start(iid: str, **over):
    env = {
        "event_id": str(uuid.uuid4()),
        "interaction_id": iid,
        "occurred_at": "2026-07-01T10:00:00Z",
        "identity": _identity(),
        "question": "How does auth work?",
        "question_kind": "initial",
    }
    env.update(over)
    return env


def _event(etype: str, *, event_id=None, detail=None, **over):
    env = {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": etype,
        "occurred_at": "2026-07-01T10:01:00Z",
        "identity": _identity(),
        "detail": detail or {},
    }
    env.update(over)
    return env


def _finish(iid: str, outcome="completed", **over):
    env = {
        "event_id": str(uuid.uuid4()),
        "interaction_id": iid,
        "occurred_at": "2026-07-01T10:05:00Z",
        "identity": _identity(),
        "outcome": outcome,
    }
    env.update(over)
    return env


# ---------------------------------------------------------------------------
# Lifecycle: start → events → finish
# ---------------------------------------------------------------------------

async def test_start_events_finish_projection(store):
    iid = "itx-1"
    r = await store.record_start(_start(iid))
    assert r["accepted"] and not r["duplicate"]

    r = await store.record_events(iid, [
        _event("sync.finished", detail={"sync_outcome": "refreshed",
                                        "pages_downloaded": 5}),
        _event("context.used", detail={"page_ids": ["p1", "p2"]}),
        _event("source.checked", detail={"files": ["a.py"], "symbols": ["F"]}),
        _event("search.performed", detail={"query": "auth", "result_count": 3}),
    ])
    assert all(x["accepted"] for x in r["results"])

    r = await store.record_finish(_finish(iid, outcome="completed",
                                          final_answer="short answer"))
    assert r["accepted"] and not r["duplicate"]

    it = await store.get_interaction(iid)
    assert it["status"] == "completed"
    assert it["question"] == "How does auth work?"
    assert it["final_answer"] == "short answer"
    assert it["sync_outcome"] == "refreshed"
    assert it["pages_used_count"] == 2
    assert it["source_checks_count"] == 2
    assert it["searches_count"] == 1
    assert it["context_assisted"] == 1
    events = await store.get_events(iid)
    assert [e["event_type"] for e in events] == [
        "interaction.started", "sync.finished", "context.used",
        "source.checked", "search.performed", "interaction.finished"]


async def test_duplicate_event_id_is_idempotent(store):
    iid = "itx-dup"
    await store.record_start(_start(iid))
    ev = _event("search.performed", detail={"query": "x", "result_count": 0})
    await store.record_events(iid, [ev])
    r = await store.record_events(iid, [ev])           # identical retry
    assert r["results"][0]["duplicate"] is True
    it = await store.get_interaction(iid)
    assert it["searches_count"] == 1                    # no double count


async def test_event_id_reuse_with_different_payload_rejected(store):
    iid = "itx-conflict"
    await store.record_start(_start(iid))
    eid = str(uuid.uuid4())
    await store.record_events(iid, [
        _event("search.performed", event_id=eid,
               detail={"query": "a", "result_count": 1})])
    with pytest.raises(DuplicateEventConflict):
        await store.record_events(iid, [
            _event("search.performed", event_id=eid,
                   detail={"query": "DIFFERENT", "result_count": 9})])


async def test_batch_is_transactional_nothing_partially_ingested(store):
    iid = "itx-txn"
    await store.record_start(_start(iid))
    before = await store.count_events()
    bad = _event("context.used", detail={"page_ids": ["p1"]})
    bad["event_type"] = "interaction.started"           # not allowed via /events
    with pytest.raises(EventValidationError):
        await store.record_events(iid, [
            _event("context.used", detail={"page_ids": ["ok"]}), bad])
    assert await store.count_events() == before          # nothing ingested
    it = await store.get_interaction(iid)
    assert it["pages_used_count"] == 0


async def test_batch_size_limits(store):
    with pytest.raises(EventValidationError):
        await store.record_events("itx-b", [])
    with pytest.raises(EventValidationError):
        await store.record_events(
            "itx-b", [_event("search.performed",
                             detail={"query": "q", "result_count": 0})] * 51)


# ---------------------------------------------------------------------------
# Start / finish semantics
# ---------------------------------------------------------------------------

async def test_duplicate_start_same_event_is_dup(store):
    iid = "itx-s"
    env = _start(iid)
    await store.record_start(env)
    r = await store.record_start(env)                    # byte-identical retry
    assert r["duplicate"] is True


async def test_second_start_different_event_conflicts(store):
    iid = "itx-s2"
    await store.record_start(_start(iid))
    with pytest.raises(InteractionConflict):
        await store.record_start(_start(iid, question="another question"))


async def test_conflicting_finish_rejected_semantic_dup_ok(store):
    iid = "itx-f"
    await store.record_start(_start(iid))
    await store.record_finish(_finish(iid, outcome="completed",
                                      final_answer="A"))
    # Semantic duplicate (new event_id, same outcome+answer) → accepted dup.
    r = await store.record_finish(_finish(iid, outcome="completed",
                                          final_answer="A"))
    assert r["duplicate"] is True
    # Conflicting outcome → rejected; closed interaction never reopens.
    with pytest.raises(InteractionConflict):
        await store.record_finish(_finish(iid, outcome="failed"))
    it = await store.get_interaction(iid)
    assert it["status"] == "completed"


async def test_finish_answer_over_cap_rejected(store, monkeypatch):
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_ANSWER_CHARS", "10")
    iid = "itx-cap"
    await store.record_start(_start(iid))
    with pytest.raises(EventValidationError):
        await store.record_finish(_finish(iid, final_answer="x" * 11))


# ---------------------------------------------------------------------------
# Out-of-order / placeholder / incomplete
# ---------------------------------------------------------------------------

async def test_out_of_order_event_creates_placeholder_late_start_fills(store):
    iid = "itx-ooo"
    await store.record_events(iid, [
        _event("context.used", detail={"page_ids": ["p1"]})])
    it = await store.get_interaction(iid)
    assert it is not None and it["status"] == "active"
    assert it["start_event_id"] is None                  # placeholder
    await store.record_start(_start(iid))
    it = await store.get_interaction(iid)
    assert it["start_event_id"] is not None
    assert it["question"] == "How does auth work?"
    assert it["pages_used_count"] == 1                   # counter preserved


async def test_incomplete_sweep_only_touches_stale_active(store):
    # Old active interaction (occurred_at far past) → incomplete.
    await store.record_start(_start("itx-old"))
    # Fresh finished interaction → untouched.
    await store.record_start(_start("itx-done"))
    await store.record_finish(_finish("itx-done"))
    n = await store.mark_incomplete_interactions(timeout_hours=1)
    assert n == 1
    assert (await store.get_interaction("itx-old"))["status"] == "incomplete"
    assert (await store.get_interaction("itx-done"))["status"] == "completed"


# ---------------------------------------------------------------------------
# Server-observed events
# ---------------------------------------------------------------------------

async def test_server_event_defaults_and_no_projection_mutation(store):
    r = await store.append_server_event({
        "event_type": "stale_update.completed",
        "outcome": "updated",
        "job_id": "job-1",
        "identity": {"repo_key": "github__o__r__b-deadbeef__en"},
        "count_value": 3,
    })
    assert r["accepted"]
    # No interaction projection was created for a server event.
    assert await store.get_interaction("job-1") is None


async def test_unknown_event_type_rejected(store):
    with pytest.raises(EventValidationError):
        await store.append_server_event({"event_type": "made.up"})


# ---------------------------------------------------------------------------
# Rebuild + retention
# ---------------------------------------------------------------------------

async def test_rebuild_matches_incremental_projection(store):
    iid = "itx-rb"
    await store.record_start(_start(iid))
    await store.record_events(iid, [
        _event("context.used", detail={"page_ids": ["p1", "p2", "p3"]}),
        _event("conflict.reported", detail={"page_id": "p1", "was_new": True}),
        _event("sync.finished", detail={"sync_outcome": "no_change"}),
    ])
    await store.record_finish(_finish(iid, outcome="conflict_found"))
    before = await store.get_interaction(iid)
    n = await store.rebuild_interactions()
    assert n == 1
    after = await store.get_interaction(iid)
    for k in ("status", "question", "sync_outcome", "pages_used_count",
              "source_checks_count", "searches_count", "conflicts_count",
              "context_assisted", "final_answer", "started_at", "finished_at"):
        assert after[k] == before[k], k


async def test_retention_answer_events_expire_sooner_and_prune(store, monkeypatch):
    monkeypatch.setenv("PRELUDE_ANALYTICS_RETENTION_DAYS", "180")
    monkeypatch.setenv("PRELUDE_ANALYTICS_ANSWER_RETENTION_DAYS", "-1")
    iid = "itx-ret"
    await store.record_start(_start(iid))
    await store.record_finish(_finish(iid, final_answer="secretish"))
    events = await store.get_events(iid)
    fin = [e for e in events if e["event_type"] == "interaction.finished"][0]
    start = [e for e in events if e["event_type"] == "interaction.started"][0]
    assert fin["expires_at"] < start["expires_at"]      # shorter retention
    deleted = await store.prune_expired()
    assert deleted == 1                                  # only the expired finish
    remaining = await store.get_events(iid)
    assert [e["event_type"] for e in remaining] == ["interaction.started"]


async def test_validation_caps(store):
    # question over 4000 chars
    with pytest.raises(EventValidationError):
        await store.record_start(_start("itx-c1", question="q" * 4001))
    # detail array over 200 elements
    with pytest.raises(EventValidationError):
        await store.record_events("itx-c2", [
            _event("context.used",
                   detail={"page_ids": [f"p{i}" for i in range(201)]})])
    # id over 128 chars
    with pytest.raises(EventValidationError):
        await store.record_start(_start("i" * 129))


async def test_clock_skew_clamped_to_server_time(store):
    iid = "itx-skew"
    await store.record_start(_start(iid, occurred_at="1999-01-01T00:00:00Z"))
    it = await store.get_interaction(iid)
    assert it["started_at"].startswith("20")             # clamped to now, not 1999
    assert not it["started_at"].startswith("1999")

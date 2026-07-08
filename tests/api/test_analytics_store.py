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


async def test_repo_key_backfill_from_later_event(store):
    """Generic-skill regression (2026-07-08): an unbound `start` (no --key
    flags) left the interaction with repo_key NULL even though a later,
    properly-flagged sync in the SAME interaction carried the resolved key —
    so the question could never enter that wiki's FAQ. Later events must
    backfill a NULL repo_key; a bound value must never be overwritten."""
    rk = "github__o__r__b-deadbeef__en"
    await store.record_start(
        _start("itx-unbound", identity=_identity(repo_key=None)))
    assert (await store.get_interaction("itx-unbound"))["repo_key"] is None
    await store.record_events("itx-unbound", [
        _event("sync.finished", detail={"sync_outcome": "refreshed"},
               identity=_identity(repo_key=rk))])
    assert (await store.get_interaction("itx-unbound"))["repo_key"] == rk
    # A conflicting key on a later event must NOT re-home the interaction.
    await store.record_events("itx-unbound", [
        _event("context.used", detail={"page_ids": ["m__p"]},
               identity=_identity(repo_key="github__x__y__b-beefdead__en"))])
    assert (await store.get_interaction("itx-unbound"))["repo_key"] == rk


async def test_faq_scan_uses_backfilled_projection_key(store):
    """The FAQ staging scan reads EVENTS, and an unbound start's event row
    keeps repo_key NULL forever (events are immutable). The scan must fall
    back to the projection's backfilled key, or such questions never reach
    the FAQ pipeline at all — the second half of the 2026-07-08 bug."""
    rk = "github__o__r__b-deadbeef__en"
    await store.record_start(
        _start("itx-scan", identity=_identity(repo_key=None)))
    rows, _, _ = await store.faq_scan_started(None)
    assert all(r["interaction_id"] != "itx-scan" for r in rows)  # unbound: skipped
    await store.record_events("itx-scan", [
        _event("sync.finished", detail={"sync_outcome": "refreshed"},
               identity=_identity(repo_key=rk))])
    rows, _, _ = await store.faq_scan_started(None)
    mine = [r for r in rows if r["interaction_id"] == "itx-scan"]
    assert len(mine) == 1 and mine[0]["repo_key"] == rk


async def test_repo_key_backfill_via_finish(store):
    """The finish path must backfill too — an interaction whose ONLY keyed
    call is `finish` still gets attributed."""
    rk = "github__o__r__b-deadbeef__en"
    await store.record_start(
        _start("itx-fin", identity=_identity(repo_key=None)))
    await store.record_finish(
        _finish("itx-fin", identity=_identity(repo_key=rk)))
    it = await store.get_interaction("itx-fin")
    assert it["repo_key"] == rk and it["status"] == "completed"


async def test_incomplete_sweep_only_touches_stale_active(store):
    # Old active interaction → incomplete. The timestamp must be DYNAMIC:
    # older than timeout_hours yet inside the 7d clock-skew clamp window
    # (the fixture's hardcoded date drifted past the window on 2026-07-08
    # and got clamped to "now", so the sweep saw nothing stale).
    from datetime import datetime, timedelta, timezone
    two_h_ago = (datetime.now(timezone.utc) - timedelta(hours=2)
                 ).strftime("%Y-%m-%dT%H:%M:%SZ")
    await store.record_start(_start("itx-old", occurred_at=two_h_ago))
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


# ---------------------------------------------------------------------------
# Codex review checkpoint 1 fixes
# ---------------------------------------------------------------------------

async def test_event_id_reuse_with_different_timestamp_is_conflict(store):
    """#1: the payload hash covers the RAW client timestamp — same fields,
    different occurred_at = conflicting reuse, not a silent duplicate."""
    iid = "itx-ts"
    await store.record_start(_start(iid))
    eid = str(uuid.uuid4())
    ev = _event("search.performed", event_id=eid,
                detail={"query": "q", "result_count": 1})
    await store.record_events(iid, [ev])
    ev2 = dict(ev); ev2["occurred_at"] = "2026-07-01T11:00:00Z"
    with pytest.raises(DuplicateEventConflict):
        await store.record_events(iid, [ev2])


async def test_finish_foreign_event_id_reuse_is_conflict(store):
    """#3: a reused event_id is checked BEFORE semantic-duplicate handling —
    finishing closed interaction B with interaction A's event_id conflicts."""
    a, b = "itx-A", "itx-B"
    await store.record_start(_start(a))
    await store.record_start(_start(b))
    fin_a = _finish(a, outcome="completed", final_answer="X")
    await store.record_finish(fin_a)
    await store.record_finish(_finish(b, outcome="completed", final_answer="X"))
    # Reuse A's finish event_id against (already closed, same outcome/answer) B.
    reuse = _finish(b, outcome="completed", final_answer="X",
                    event_id=fin_a["event_id"])
    with pytest.raises(DuplicateEventConflict):
        await store.record_finish(reuse)


async def test_detail_contracts_enforced(store):
    """#4: per-type detail contracts reject malformed events at intake."""
    iid = "itx-dc"
    await store.record_start(_start(iid))
    with pytest.raises(EventValidationError):   # sync.finished without outcome
        await store.record_events(iid, [_event("sync.finished", detail={})])
    with pytest.raises(EventValidationError):   # page_ids not a list
        await store.record_events(iid, [
            _event("context.used", detail={"page_ids": "not-a-list"})])
    with pytest.raises(EventValidationError):   # search without query
        await store.record_events(iid, [
            _event("search.performed", detail={"result_count": 1})])
    with pytest.raises(EventValidationError):   # source.checked empty
        await store.record_events(iid, [_event("source.checked", detail={})])


async def test_non_finite_json_rejected(store):
    """#5: NaN/Infinity would break SQLite json_extract — rejected."""
    iid = "itx-nan"
    await store.record_start(_start(iid))
    with pytest.raises(EventValidationError):
        await store.record_events(iid, [
            _event("search.performed",
                   detail={"query": "q", "result_count": 1,
                           "latency": float("nan")})])


async def test_evidence_class_enforced(store):
    """#10: a skill-only type can't arrive server-observed and vice versa."""
    with pytest.raises(EventValidationError):
        await store.append_server_event({          # server-observed sync.finished
            "event_type": "sync.finished",
            "detail": {"sync_outcome": "refreshed"}})
    # Dual-class conflict.reported is fine in both classes.
    r = await store.append_server_event({
        "event_type": "conflict.reported", "source": "api",
        "detail": {"was_new": True}})
    assert r["accepted"]


async def test_prune_clears_projection_answer(store, monkeypatch):
    """#2: when the answer-bearing finish event expires, the projection's
    final_answer copy must go with it."""
    monkeypatch.setenv("PRELUDE_ANALYTICS_ANSWER_RETENTION_DAYS", "-1")
    iid = "itx-ansret"
    await store.record_start(_start(iid))
    await store.record_finish(_finish(iid, final_answer="expiring"))
    assert (await store.get_interaction(iid))["final_answer"] == "expiring"
    await store.prune_expired()
    it = await store.get_interaction(iid)
    assert it is not None                     # start event still retained
    assert it["final_answer"] is None         # answer gone with its event


async def test_max_events_cap_enforced(store, monkeypatch):
    """#11: PRELUDE_ANALYTICS_MAX_EVENTS deletes oldest rows beyond the cap."""
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_EVENTS", "3")
    iid = "itx-cap-ev"
    await store.record_start(_start(iid))
    for i in range(5):
        await store.record_events(iid, [
            _event("search.performed",
                   detail={"query": f"q{i}", "result_count": 0})])
    assert await store.count_events() == 6
    await store.prune_expired()
    assert await store.count_events() == 3


async def test_rebuild_restores_identity_from_late_start(store):
    """#6: rebuild must COALESCE identity from the start event exactly like
    the incremental path (sparse placeholder → late start fills)."""
    iid = "itx-rbid"
    sparse = _event("search.performed",
                    detail={"query": "q", "result_count": 0})
    sparse["identity"] = {}                       # placeholder with NO identity
    await store.record_events(iid, [sparse])
    await store.record_start(_start(iid))         # full identity arrives late
    incremental = await store.get_interaction(iid)
    assert incremental["actor_id"] == "actor-1"
    await store.rebuild_interactions()
    rebuilt = await store.get_interaction(iid)
    for k in ("repo_key", "installation_id", "actor_id", "session_id"):
        assert rebuilt[k] == incremental[k], k

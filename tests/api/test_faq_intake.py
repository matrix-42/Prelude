"""S2 tests — analytics read-only FAQ surface + intake staging + recompute.

Contract: docs/FAQ_DESIGN.md §3.4 (replay-safe intake, coverage check),
§5/§6 steps 1+4 (fingerprint precheck, signal rebuild). Zero LLM. The analytics
store is exercised through its REAL intake API (record_start/record_events) so
the read methods are tested against genuinely-projected rows — never seeded by
hand into the DB.
"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from api.analytics_store import AnalyticsStore
from api.faq_intake import (
    _effective_window_start,
    _matches_ignored,
    active_repo_keys_in_window,
    precheck_pending,
    recompute_repo_scores,
    stage_new_questions,
)
from api.faq_store import FaqConfig, FAQStore, question_hash

pytestmark = pytest.mark.integration

RK = "github__acme__shop__b-0011223344556677__en"
RK2 = "github__acme__billing__b-8899aabbccddeeff__en"
NOW = datetime.now(timezone.utc)


@pytest.fixture
def astore(tmp_path, monkeypatch):
    # These tests backfill historical occurred_at values; the analytics intake
    # clamps anything older than the skew guard (analytics_store.py:383-389)
    # to server time, which would fold every "days_ago" event into today.
    monkeypatch.setenv("PRELUDE_ANALYTICS_MAX_CLOCK_SKEW_DAYS", "365")
    return AnalyticsStore(db_path=str(tmp_path / "analytics.db"))


@pytest.fixture
def fstore(tmp_path):
    return FAQStore(db_path=str(tmp_path / "faq.db"))


def _identity(rk=RK, session="sess-1"):
    return {
        "repo_key": rk, "repo_name": "shop", "repo_owner": "acme",
        "branch": "main", "subfolder": "",
        "installation_id": "inst-1", "machine_id": "m-1", "actor_id": "a-1",
        "session_id": session, "session_provenance": "best_effort_local",
        "skill_version": "2.1.0",
    }


async def _ask(astore, question, *, rk=RK, session="sess-1", days_ago=0,
               iid=None):
    iid = iid or f"itx-{uuid.uuid4().hex[:8]}"
    occurred = (NOW - timedelta(days=days_ago)).isoformat()
    r = await astore.record_start({
        "event_id": str(uuid.uuid4()),
        "interaction_id": iid,
        "occurred_at": occurred,
        "identity": _identity(rk, session),
        "question": question,
        "question_kind": "initial",
    })
    assert r["accepted"]
    return iid


# ---------------------------------------------------------------------------
# Read-only analytics surface
# ---------------------------------------------------------------------------

async def test_faq_scan_started_returns_projected_questions(astore):
    await _ask(astore, "How does auth work?")
    await _ask(astore, "How is tax computed?", rk=RK2)
    rows, hwm, last_id = await astore.faq_scan_started(None)
    assert {r["question"] for r in rows} == \
        {"How does auth work?", "How is tax computed?"}
    assert all(r["event_id"] and r["repo_key"] and r["received_at"]
               for r in rows)
    assert hwm == rows[-1]["received_at"]
    # received_at-based rescan with overlap returns the same rows (idempotent
    # discovery — dedup happens at the ledger anti-join, not here).
    rows2, _, _ = await astore.faq_scan_started(rows[0]["received_at"])
    assert len(rows2) == len(rows)


async def test_faq_window_interactions_minimal_columns(astore):
    await _ask(astore, "Q in window?", days_ago=1)
    await _ask(astore, "Q outside window?", days_ago=50)
    since = (NOW - timedelta(days=10)).isoformat()
    rows = await astore.faq_window_interactions(since, repo_key=RK)
    assert [r["question"] for r in rows] == ["Q in window?"]
    assert set(rows[0].keys()) == {"repo_key", "question", "session_id",
                                   "started_at"}


async def test_faq_page_ids_for_reads_untrusted_hints(astore):
    iid = await _ask(astore, "Which pages?")
    await astore.record_events(iid, [{
        "event_id": str(uuid.uuid4()),
        "event_type": "context.used",
        "occurred_at": NOW.isoformat(),
        "identity": _identity(),
        "detail": {"page_ids": ["core__tax", "core__auth"]},
    }, {
        "event_id": str(uuid.uuid4()),
        "event_type": "search.performed",
        "occurred_at": NOW.isoformat(),
        "identity": _identity(),
        "detail": {"query": "tax", "result_count": 2,
                   "selected_page_ids": ["core__tax", "billing__rates"]},
    }])
    got = await astore.faq_page_ids_for([iid, "nonexistent"])
    assert got == {iid: ["core__tax", "core__auth", "billing__rates"]}


async def test_faq_oldest_started_at(astore):
    assert await astore.faq_oldest_started_at() is None
    await _ask(astore, "old?", days_ago=30)
    await _ask(astore, "new?", days_ago=1)
    oldest = await astore.faq_oldest_started_at()
    assert oldest.startswith((NOW - timedelta(days=30)).isoformat()[:10])


# ---------------------------------------------------------------------------
# Intake staging (§6 step 1 STAGE)
# ---------------------------------------------------------------------------

async def test_stage_is_idempotent_and_advances_hwm(astore, fstore):
    cfg = FaqConfig()
    await _ask(astore, "q one?")
    await _ask(astore, "q two?", rk=RK2)
    rid = await fstore.open_run(None, "{}")
    stats = await stage_new_questions(astore, fstore, cfg, rid)
    assert stats == {"scanned": 2, "staged": 2, "ignored": 0}
    assert await fstore.latest_scan_hwm() is not None
    # Replay: overlap rescan rediscovers the events; the event_id anti-join
    # stages nothing new (crash-replay safety, §3.4).
    stats2 = await stage_new_questions(astore, fstore, cfg, rid)
    assert stats2["staged"] == 0
    assert len(await fstore.pending_rows()) == 2


async def test_ignored_patterns_filter_at_intake(astore, fstore):
    cfg = FaqConfig(ignored_patterns=["hello", "^test\\b"])
    await _ask(astore, "hello there")
    await _ask(astore, "Test question please ignore")
    await _ask(astore, "How does auth work?")
    rid = await fstore.open_run(None, "{}")
    stats = await stage_new_questions(astore, fstore, cfg, rid)
    assert stats["ignored"] == 2
    pending = await fstore.pending_rows()
    assert [r["question"] for r in pending] == ["How does auth work?"]


def test_matches_ignored_substring_and_regex():
    assert _matches_ignored("Hello World", ["hello"])
    assert _matches_ignored("test question", [r"^test\b"])
    assert not _matches_ignored("contest rules?", [r"^test\b"])
    assert not _matches_ignored("real question", ["["])  # bad regex ≠ crash


# ---------------------------------------------------------------------------
# Precheck (§6 step 1 CONSUME) — fingerprint hits consumed, rest → merge
# ---------------------------------------------------------------------------

async def test_precheck_routes_new_questions_to_merge(astore, fstore):
    cfg = FaqConfig()
    await _ask(astore, "brand new question?")
    rid = await fstore.open_run(None, "{}")
    await stage_new_questions(astore, fstore, cfg, rid)
    to_merge = await precheck_pending(fstore, cfg, rid)
    assert list(to_merge.keys()) == [RK]
    assert to_merge[RK][0]["question"] == "brand new question?"
    # Not consumed: the row stays pending until a merge decision applies.
    assert len(await fstore.pending_rows()) == 1


async def test_precheck_consumes_exact_hits_without_double_count(astore, fstore):
    cfg = FaqConfig()
    from api.job_model import now_aware
    cid = await fstore.create_cluster(
        RK, "How is tax computed?", question="How is tax computed?",
        event_id=None, run_id="seed", now_iso=now_aware().isoformat())
    await _ask(astore, "how IS tax computed?", session="s2")   # same hash
    rid = await fstore.open_run(None, "{}")
    await stage_new_questions(astore, fstore, cfg, rid)
    to_merge = await precheck_pending(fstore, cfg, rid)
    assert to_merge == {}                                       # consumed
    assert (await fstore.pending_rows()) == []
    v = await fstore.lookup_variant(RK, question_hash("How is tax computed?"))
    assert v["count"] == 2
    # Crash-replay: run precheck again — row already done, count unchanged.
    await precheck_pending(fstore, cfg, rid)
    v = await fstore.lookup_variant(RK, question_hash("How is tax computed?"))
    assert v["count"] == 2                                      # no double count


async def test_precheck_per_repo_cap_spillover_stays_pending(astore, fstore):
    cfg = FaqConfig(max_new_per_repo_per_run=1)
    await _ask(astore, "q A?")
    await _ask(astore, "q B?")
    rid = await fstore.open_run(None, "{}")
    await stage_new_questions(astore, fstore, cfg, rid)
    to_merge = await precheck_pending(fstore, cfg, rid)
    assert len(to_merge[RK]) == 1                               # capped (O6)
    assert len(await fstore.pending_rows()) == 2                # both pending


# ---------------------------------------------------------------------------
# Recompute (§6 step 4) — window rebuild, coverage shrink, row guard
# ---------------------------------------------------------------------------

async def _cluster_for(fstore, question, rk=RK):
    from api.job_model import now_aware
    return await fstore.create_cluster(
        rk, question, question=question, event_id=None, run_id="seed",
        now_iso=now_aware().isoformat())


async def test_recompute_scores_from_real_window(astore, fstore):
    cfg = FaqConfig()
    cid = await _cluster_for(fstore, "How is tax computed?")
    # 3 sessions today + 1 (same q) 40 days ago.
    for s in ("s1", "s2", "s3"):
        await _ask(astore, "How is tax computed?", session=s)
    await _ask(astore, "how is TAX computed?", session="s1", days_ago=40)
    await _ask(astore, "unclustered question?", session="s1")   # no cluster
    stats = await recompute_repo_scores(astore, fstore, RK, cfg)
    assert stats["matched"] == 4 and stats["signal_rows"] == 2
    row = await fstore.get_cluster(cid)
    # today: min(3,5)+3*2 = 9 ; 40d ago: 1+2 = 3 decayed by 0.5^(40/30)
    assert row["freshness"] == pytest.approx(9.0 + 3.0 * 0.5 ** (40 / 30), rel=1e-3)
    assert row["uniq_sessions_100d"] == 3     # TRUE distinct: s1 spans days
    assert row["rank_7d"] == 1
    # Idempotent: rebuild again → identical.
    await recompute_repo_scores(astore, fstore, RK, cfg)
    assert (await fstore.get_cluster(cid))["freshness"] == \
        pytest.approx(row["freshness"])


async def test_recompute_row_guard_truncates_in_query(astore, fstore):
    cfg = FaqConfig(recompute_max_rows=2)
    cid = await _cluster_for(fstore, "q?")
    for i in range(4):
        await _ask(astore, "q?", session=f"s{i}", days_ago=i)
    stats = await recompute_repo_scores(astore, fstore, RK, cfg)
    assert stats["truncated"] == 1          # flag: ≥1 older row cut (S2R #4)
    assert stats["window_rows"] == 2
    # NEWEST rows survive the guard: the two most recent days scored.
    row = await fstore.get_cluster(cid)
    assert row["score_7d"] > 0


async def test_stage_full_batch_does_not_starve(astore, fstore):
    """S2R #1: once the overlap holds a full batch of already-staged events,
    the loop must advance past them and still reach newer events."""
    cfg = FaqConfig(max_new_global_per_run=2)
    await _ask(astore, "old A?")
    await _ask(astore, "old B?")
    rid = await fstore.open_run(None, "{}")
    s1 = await stage_new_questions(astore, fstore, cfg, rid)
    assert s1["staged"] == 2                # full batch staged
    await _ask(astore, "the NEW question?")
    s2 = await stage_new_questions(astore, fstore, cfg, rid)
    assert s2["staged"] == 1                # not starved by the full overlap
    qs = {r["question"] for r in await fstore.pending_rows()}
    assert "the NEW question?" in qs


async def test_recompute_excludes_future_skewed_events(astore, fstore):
    """S2R #3: analytics accepts future timestamps up to the skew guard; they
    must not contribute to freshness or window sessions."""
    cfg = FaqConfig()
    cid = await _cluster_for(fstore, "future q?")
    await _ask(astore, "future q?", session="sf", days_ago=-3)  # +3d future
    stats = await recompute_repo_scores(astore, fstore, RK, cfg)
    assert stats["matched"] == 0 and stats["signal_rows"] == 0
    row = await fstore.get_cluster(cid)
    assert row["freshness"] == 0.0 and row["uniq_sessions_100d"] == 0


def test_effective_window_shrinks_to_actual_coverage():
    cfg = FaqConfig(lookback_days=100)
    # Analytics only retains 10 days → window starts there, not at -100d.
    oldest = (NOW - timedelta(days=10)).isoformat()
    start = _effective_window_start(cfg, NOW, oldest)
    assert (NOW - start).days <= 10
    # Coverage exceeding lookback keeps the configured window.
    oldest = (NOW - timedelta(days=300)).isoformat()
    start = _effective_window_start(cfg, NOW, oldest)
    assert (NOW - start).days >= 99


async def test_active_repo_keys_in_window(astore, fstore):
    cfg = FaqConfig()
    await _ask(astore, "a?", rk=RK)
    await _ask(astore, "b?", rk=RK2)
    keys = await active_repo_keys_in_window(astore, cfg)
    assert keys == sorted([RK, RK2])

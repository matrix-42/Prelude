"""S1 unit tests for api/faq_store.py — scoring pure functions + state machine.

Contract: docs/FAQ_DESIGN.md §4 (DDL), §5 (signals & scores), §8 (admission/
eviction, two routes), §9 (GC bounds). Zero LLM anywhere in this file.
"""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from api.faq_store import (
    AdmissionCandidate,
    FaqConfig,
    FAQStore,
    daily_signal,
    decay_weight,
    freshness_from_signals,
    make_cluster_id,
    make_slug,
    normalize_question,
    question_hash,
    window_sum,
)

pytestmark = pytest.mark.unit

NOW = datetime.now(timezone.utc)  # dynamic: frozen date expired live-tombstone windows mid-session
CFG = FaqConfig()
RK = "github__acme__shop__b-0011223344556677__en"


def day(offset: int) -> str:
    return (NOW - timedelta(days=offset)).strftime("%Y-%m-%d")


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


@pytest.fixture()
def store(tmp_path):
    return FAQStore(db_path=str(tmp_path / "faq.db"))


# ---------------------------------------------------------------------------
# Pure functions (§5) — table-driven
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("text_a,text_b,equal", [
    ("How is tax computed?", "how   is TAX computed?", True),      # ws + case
    ("café rate", "café rate", True),                   # NFC
    ("How is tax computed?", "Where does tax come from?", False),
])
def test_normalize_and_hash(text_a, text_b, equal):
    assert (normalize_question(text_a) == normalize_question(text_b)) is equal
    assert (question_hash(text_a) == question_hash(text_b)) is equal
    assert len(question_hash(text_a)) == 64  # FULL sha256 — Codex B10


@pytest.mark.parametrize("q,s,expected", [
    (0, 0, 0.0),
    (1, 1, 3.0),      # one genuine ask: 1 + 2 (the top-up floor case)
    (3, 3, 9.0),      # three sessions, one ask each — passes gate same day
    (10, 1, 7.0),     # single-session spam: q capped at 5 + 2 → can't reach 8
    (5, 2, 9.0),
    (-1, -1, 0.0),    # defensive clamp
])
def test_daily_signal(q, s, expected):
    assert daily_signal(q, s, CFG) == expected


def test_decay_weight_half_life():
    assert decay_weight(0, 30) == 1.0
    assert decay_weight(30, 30) == pytest.approx(0.5)
    assert decay_weight(90, 30) == pytest.approx(0.125)
    assert decay_weight(-5, 30) == 1.0  # future/today clamps to weight 1


def test_freshness_window_and_decay():
    signals = [(day(0), 9.0), (day(30), 8.0), (day(101), 100.0)]
    got = freshness_from_signals(signals, NOW, CFG)
    # day 101 is outside the 100d lookback and contributes nothing.
    assert got == pytest.approx(9.0 + 8.0 * 0.5)


def test_freshness_boundary_matches_window_sum():
    """codex report-review #1: both readings share the half-open window —
    age == lookback_days is OUT, and future-dated days (clock skew) are OUT
    for both, never counted at decay_weight's clamped full weight."""
    at_edge = [(day(CFG.lookback_days), 50.0)]
    assert freshness_from_signals(at_edge, NOW, CFG) == 0.0
    assert window_sum(at_edge, NOW, CFG.lookback_days) == 0.0
    future = [(day(-2), 50.0)]
    assert freshness_from_signals(future, NOW, CFG) == 0.0
    assert window_sum(future, NOW, CFG.lookback_days) == 0.0
    inside = [(day(CFG.lookback_days - 1), 10.0)]
    assert freshness_from_signals(inside, NOW, CFG) == pytest.approx(
        10.0 * 0.5 ** ((CFG.lookback_days - 1) / CFG.half_life_days))
    assert window_sum(inside, NOW, CFG.lookback_days) == 10.0


def test_window_sum_plain_no_decay():
    signals = [(day(1), 3.0), (day(6), 4.0), (day(8), 5.0)]
    assert window_sum(signals, NOW, 7) == pytest.approx(7.0)    # day 8 excluded
    assert window_sum(signals, NOW, 30) == pytest.approx(12.0)  # no decay


def test_slug_and_global_id():
    assert make_slug("How does STALE update pick pages?") == \
        "how-does-stale-update-pick-pages"
    a = make_cluster_id(RK, "x")
    b = make_cluster_id("github__acme__shop__b-9999999999999999__en", "x")
    assert a != b  # same slug, different repo → globally distinct (r2 #B11)


# ---------------------------------------------------------------------------
# Store basics: create / variant / revival (three-state lifecycle §1)
# ---------------------------------------------------------------------------

def _mk_cluster(store, q="How is tax computed?", canonical=None, rk=RK):
    return run(store.create_cluster(
        rk, canonical or q, question=q, event_id=None, run_id="r1",
        now_iso=NOW.isoformat()))


def test_create_cluster_latent_with_variant(store):
    cid = _mk_cluster(store)
    row = run(store.get_cluster(cid))
    assert row["status"] == "latent"
    v = run(store.lookup_variant(RK, question_hash("how is tax computed?")))
    assert v is not None and v["cluster_id"] == cid


def test_slug_collision_gets_suffix(store):
    a = _mk_cluster(store, q="How is tax computed?")
    b = run(store.create_cluster(
        RK, "How is tax computed?", question="how IS tax computed???",
        event_id=None, run_id="r1", now_iso=NOW.isoformat()))
    assert a != b
    assert run(store.get_cluster(b))["slug"].endswith("-2")


def test_bump_variant_revives_archived(store):
    cid = _mk_cluster(store)
    # archive + slim it via the state machine's private helper path:
    conn = sqlite3.connect(run(_dbpath(store)))
    conn.execute("UPDATE clusters SET status='archived' WHERE id=?", (cid,))
    conn.execute("UPDATE variants SET question=NULL, norm_text=NULL"
                 " WHERE cluster_id=?", (cid,))
    conn.commit(); conn.close()
    # Production flow: bump only ever consumes a STAGED pending ledger row
    # (claim-first, S2R #2) — stage it as precheck would have.
    run(store.stage_intake([{"event_id": "e1", "repo_key": RK,
                             "interaction_id": "i1",
                             "question": "How is tax computed?",
                             "occurred_at": NOW.isoformat()}], CFG))
    got = run(store.bump_variant(
        RK, question_hash("How is tax computed?"), event_id="e1", run_id="r2",
        now_iso=NOW.isoformat(), norm_text=normalize_question("How is tax computed?"),
        question="How is tax computed?"))
    assert got == cid
    row = run(store.get_cluster(cid))
    assert row["status"] == "latent"  # exact-fingerprint revival (§1)
    v = run(store.lookup_variant(RK, question_hash("How is tax computed?")))
    assert v["question"] is not None  # revival un-slims the variant text


async def _dbpath(store):
    return store._db_path


# ---------------------------------------------------------------------------
# Recompute + scores (§5)
# ---------------------------------------------------------------------------

def test_rescore_freshness_ranks_and_uniq(store):
    a = _mk_cluster(store, q="q one?", canonical="q one?")
    b = _mk_cluster(store, q="q two?", canonical="q two?")
    rows = [
        (a, day(0), 3, 3),   # signal 9 today
        (b, day(0), 1, 1),   # signal 3 today
        (b, day(40), 5, 2),  # signal 9 forty days ago (decayed ~0.397)
    ]
    run(store.replace_signals_and_rescore(RK, rows, {a: 3, b: 2}, CFG, NOW))
    ra, rb = run(store.get_cluster(a)), run(store.get_cluster(b))
    assert ra["freshness"] == pytest.approx(9.0)
    assert rb["freshness"] == pytest.approx(3.0 + 9.0 * 0.5 ** (40 / 30))
    assert ra["uniq_sessions_100d"] == 3 and rb["uniq_sessions_100d"] == 2
    assert ra["rank_7d"] == 1 and rb["rank_7d"] == 2      # 40d-old signal absent
    assert rb["score_100d"] == pytest.approx(12.0)         # plain sum, no decay
    # Rebuild is idempotent (cache-not-ledger): run again, same numbers.
    run(store.replace_signals_and_rescore(RK, rows, {a: 3, b: 2}, CFG, NOW))
    assert run(store.get_cluster(a))["freshness"] == pytest.approx(9.0)


# ---------------------------------------------------------------------------
# State machine (§6 step 5 / §8) — the cross-product
# ---------------------------------------------------------------------------

def _seed_cluster(store, *, slug, status="latent", freshness=0.0, uniq=0,
                  pinned=0, grace_until=None, last_seen=None,
                  last_gen_attempt_at=None, rk=RK):
    cid = make_cluster_id(rk, slug)
    conn = sqlite3.connect(store._db_path)
    conn.execute(
        "INSERT INTO clusters (id, repo_key, slug, canonical, status, pinned,"
        " grace_until, freshness, uniq_sessions_100d, last_gen_attempt_at,"
        " first_seen, last_seen, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (cid, rk, slug, slug, status, pinned, grace_until, freshness, uniq,
         last_gen_attempt_at, NOW.isoformat(),
         (last_seen or NOW.isoformat()), NOW.isoformat(), NOW.isoformat()))
    conn.commit(); conn.close()
    return cid


def _admissions(store, cfg=None):
    return run(store.run_state_machine(RK, cfg or CFG, NOW)).admissions


def test_route1_absolute_gate(store):
    hot = _seed_cluster(store, slug="hot", freshness=9.0, uniq=2)
    _seed_cluster(store, slug="cold", freshness=7.9, uniq=2)      # below freshness
    _seed_cluster(store, slug="solo", freshness=20.0, uniq=1)     # below sessions
    plan = _admissions(store)
    r1 = [c for c in plan if c.route == 1]
    assert [c.cluster_id for c in r1] == [hot]


def test_route1_eviction_dual_margin(store):
    cfg = FaqConfig(served_limit=1, topup_enabled=False)
    _seed_cluster(store, slug="incumbent", status="served", freshness=10.0)
    # ratio pass but abs fail: 10*1.10=11 ≤ 10.9? 10.9 < 11 → ratio FAIL too;
    # use 11.05: ratio ok (>=11), abs needs >= 11 → 11.05 passes both? abs
    # margin is +1.0 → needs ≥ 11.0. 11.05 passes. Verify only-just-below fails.
    weak = _seed_cluster(store, slug="weak", freshness=10.5, uniq=2)
    plan = _admissions(store, cfg)
    assert plan == []  # 10.5 < 11.0 → stays latent
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET freshness = 11.5 WHERE id = ?", (weak,))
    conn.commit(); conn.close()
    plan = _admissions(store, cfg)
    assert len(plan) == 1 and plan[0].victim_id is not None
    assert plan[0].cluster_id == weak and plan[0].route == 1


def test_all_served_pinned_or_grace_candidate_stays_latent(store):
    cfg = FaqConfig(served_limit=2, topup_enabled=False)
    _seed_cluster(store, slug="pin", status="served", freshness=1.0, pinned=1)
    _seed_cluster(store, slug="graced", status="served", freshness=1.0,
                  grace_until=(NOW + timedelta(days=7)).isoformat())
    _seed_cluster(store, slug="hot", freshness=50.0, uniq=5)
    assert _admissions(store, cfg) == []  # the §13 boundary case


def test_grace_expiry_makes_victim_evictable(store):
    cfg = FaqConfig(served_limit=1, topup_enabled=False)
    _seed_cluster(store, slug="stale-grace", status="served", freshness=1.0,
                  grace_until=(NOW - timedelta(days=1)).isoformat())
    hot = _seed_cluster(store, slug="hot", freshness=50.0, uniq=5)
    plan = _admissions(store, cfg)
    assert len(plan) == 1 and plan[0].cluster_id == hot
    assert plan[0].victim_id == make_cluster_id(RK, "stale-grace")


def test_route2_topup_free_slots_only(store):
    cfg = FaqConfig(served_limit=2)
    _seed_cluster(store, slug="served1", status="served", freshness=9.0)
    one_ask = _seed_cluster(store, slug="one-ask", freshness=3.0, uniq=1)
    _seed_cluster(store, slug="noise", freshness=2.8, uniq=1)   # below floor (2.9)
    plan = _admissions(store, cfg)
    r2 = [c for c in plan if c.route == 2]
    assert [c.cluster_id for c in r2] == [one_ask]
    assert all(c.victim_id is None for c in r2)  # top-up NEVER evicts


def test_route2_floor_admits_prior_day_single_ask(store):
    """Floor 2.9 exists precisely so a single genuine ask from the previous
    calendar day (signal 3.0 decayed one night: 3.0 * 0.5**(1/30) ≈ 2.93)
    still qualifies — the documented §8 cold-start intent. Two nights out
    (≈2.86) stays below the floor."""
    cfg = FaqConfig(served_limit=10)
    prior_day = _seed_cluster(store, slug="prior-day", freshness=2.93, uniq=1)
    _seed_cluster(store, slug="two-days", freshness=2.86, uniq=1)
    r2 = [c.cluster_id for c in _admissions(store, cfg) if c.route == 2]
    assert r2 == [prior_day]


def test_route2_respects_cooldown_and_cap(store):
    cfg = FaqConfig(served_limit=10, topup_max_per_run=2)
    recently_failed = _seed_cluster(
        store, slug="failed", freshness=6.0, uniq=1,
        last_gen_attempt_at=(NOW - timedelta(hours=6)).isoformat())
    ok1 = _seed_cluster(store, slug="ok1", freshness=5.0, uniq=1)
    ok2 = _seed_cluster(store, slug="ok2", freshness=4.0, uniq=1)
    ok3 = _seed_cluster(store, slug="ok3", freshness=3.5, uniq=1)
    plan = _admissions(store, cfg)
    r2 = [c.cluster_id for c in plan if c.route == 2]
    assert recently_failed not in r2          # cooldown (r4 #6)
    assert r2 == [ok1, ok2]                   # ranked, capped at 2
    assert ok3 not in r2


def test_route2_disabled_when_full(store):
    cfg = FaqConfig(served_limit=1)
    _seed_cluster(store, slug="s", status="served", freshness=100.0, pinned=1)
    _seed_cluster(store, slug="l", freshness=6.0, uniq=1)
    assert _admissions(store, cfg) == []      # no free slot → no top-up


def test_latent_cold_archives_and_slims(store):
    old = (NOW - timedelta(days=CFG.latent_ttl_days + 1)).isoformat()
    cid = _mk_cluster(store)
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET last_seen = ?, freshness = 1 WHERE id = ?",
                 (old, cid))
    conn.execute("INSERT INTO daily_signals VALUES (?, ?, 1, 1)",
                 (cid, day(CFG.latent_ttl_days + 9)))
    conn.commit(); conn.close()
    res = run(store.run_state_machine(RK, CFG, NOW))
    assert cid in res.archived
    conn = sqlite3.connect(store._db_path)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT status FROM clusters WHERE id=?",
                        (cid,)).fetchone()["status"] == "archived"
    v = conn.execute("SELECT * FROM variants WHERE cluster_id=?", (cid,)).fetchone()
    assert v is not None and v["question"] is None      # slimmed, mapping kept
    assert conn.execute("SELECT COUNT(*) c FROM daily_signals WHERE cluster_id=?",
                        (cid,)).fetchone()["c"] == 0
    conn.close()


def test_archived_ttl_physical_delete_cascades(store):
    cid = _mk_cluster(store)
    dead = (NOW - timedelta(days=400)).isoformat()
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET status='archived', last_seen=? WHERE id=?",
                 (dead, cid))
    conn.commit(); conn.close()
    run(store.run_state_machine(RK, CFG, NOW))
    conn = sqlite3.connect(store._db_path)
    assert conn.execute("SELECT COUNT(*) FROM clusters").fetchone()[0] == 0
    # FK CASCADE (r3 #4): variants must be gone too.
    assert conn.execute("SELECT COUNT(*) FROM variants").fetchone()[0] == 0
    conn.close()


def test_numeric_caps_archive_weakest(store):
    cfg = FaqConfig(max_latent_per_repo=2)
    keep1 = _seed_cluster(store, slug="k1", freshness=10.0)
    keep2 = _seed_cluster(store, slug="k2", freshness=9.0)
    drop = _seed_cluster(store, slug="d", freshness=1.0)
    res = run(store.run_state_machine(RK, cfg, NOW))
    assert drop in res.cap_evicted
    conn = sqlite3.connect(store._db_path)
    conn.row_factory = sqlite3.Row
    statuses = {r["id"]: r["status"] for r in
                conn.execute("SELECT id, status FROM clusters").fetchall()}
    conn.close()
    assert statuses[drop] == "archived"
    assert statuses[keep1] == statuses[keep2] == "latent"


# ---------------------------------------------------------------------------
# Publication transitions (§6 step 6 semantics at the store layer)
# ---------------------------------------------------------------------------

def _publish(store, cid, *, route=1, victim=None, cleared=(), cfg=None,
             cleared_cids=()):
    run(store.commit_publication(
        cid, route=route, victim_id=victim, page_content_hash="h" * 64,
        wiki_commit="abc123", cited_files=["src/tax/TaxService.java"],
        variants_count=1, answer_source="source",
        cleared_reasons=list(cleared), cleared_conflict_ids=list(cleared_cids),
        cfg=cfg or CFG, now=NOW))


def test_publication_promotes_and_demotes_atomically(store):
    cand = _seed_cluster(store, slug="cand", freshness=20.0, uniq=3)
    victim = _seed_cluster(store, slug="victim", status="served", freshness=1.0)
    _publish(store, cand, victim=victim)
    c, v = run(store.get_cluster(cand)), run(store.get_cluster(victim))
    assert c["status"] == "served" and c["grace_until"] is not None
    assert c["page_content_hash"] == "h" * 64
    assert v["status"] == "latent"
    # victim's page is tombstoned, not deleted (r2 #B4)
    ts = run(store.live_tombstone_paths(RK))
    assert "modules/prelude-faq/pages/victim.md" in ts


def test_route2_publication_gets_no_grace(store):
    cid = _seed_cluster(store, slug="topup", freshness=4.0, uniq=1)
    _publish(store, cid, route=2)
    row = run(store.get_cluster(cid))
    assert row["status"] == "served"
    assert row["grace_until"] is None and row["no_grace"] == 1  # r4 #3-high


def test_publication_cancels_own_tombstone(store):
    cid = _seed_cluster(store, slug="phoenix", freshness=9.0, uniq=2)
    conn = sqlite3.connect(store._db_path)
    conn.execute("INSERT INTO tombstones VALUES (?, ?, ?, ?)",
                 (RK, "modules/prelude-faq/pages/phoenix.md", NOW.isoformat(),
                  (NOW + timedelta(hours=48)).isoformat()))
    conn.commit(); conn.close()
    _publish(store, cid)
    assert "modules/prelude-faq/pages/phoenix.md" not in \
        run(store.live_tombstone_paths(RK))  # r3 #4 cancellation


def test_compare_and_clear_regen_reasons(store):
    cid = _seed_cluster(store, slug="rr", status="served", freshness=9.0)
    run(store.add_regen_reason(cid, "conflict", conflict_id=7))
    run(store.add_regen_reason(cid, "stale"))
    # HR #2: clearing the 'conflict' REASON while id 7 is still pending must
    # KEEP the reason — otherwise the finalize sweep would resolve a conflict
    # that arrived during generation against a pre-dating page.
    _publish(store, cid, cleared=("conflict",))
    row = run(store.get_cluster(cid))
    assert json.loads(row["regen_reasons"]) == ["conflict", "stale"]
    # Clearing the ID as well (the real publication path) drops the reason;
    # 'stale' arrived mid-gen and survives (r2 #10).
    _publish(store, cid, cleared=("conflict",), cleared_cids=(7,))
    row = run(store.get_cluster(cid))
    assert json.loads(row["regen_reasons"]) == ["stale"]
    assert row["failed_regens"] == 0


def test_failed_gen_keeps_page_and_counts(store):
    cid = _seed_cluster(store, slug="flaky", status="served", freshness=9.0)
    assert run(store.record_failed_gen(cid, NOW)) == 1
    assert run(store.record_failed_gen(cid, NOW)) == 2
    row = run(store.get_cluster(cid))
    assert row["status"] == "served"          # a failed regen never deletes
    assert row["answer_source"] == "failed"


def test_demote_tombstones_page(store):
    cid = _seed_cluster(store, slug="down", status="served", freshness=1.0)
    run(store.demote_cluster(cid, CFG, NOW))
    assert run(store.get_cluster(cid))["status"] == "latent"
    assert "modules/prelude-faq/pages/down.md" in run(store.live_tombstone_paths(RK))


# ---------------------------------------------------------------------------
# Cross-job flag channel (§11)
# ---------------------------------------------------------------------------

def test_flag_citing_clusters_only_matching_served(store):
    # Source-only rule: the flag channel intersects cited SOURCE FILES.
    hit = _seed_cluster(store, slug="hit", status="served")
    miss = _seed_cluster(store, slug="miss", status="served")
    lat = _seed_cluster(store, slug="lat", status="latent")
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET cited_files = ? WHERE id = ?",
                 (json.dumps(["src/tax/TaxService.java"]), hit))
    conn.execute("UPDATE clusters SET cited_files = ? WHERE id = ?",
                 (json.dumps(["src/tax/TaxService.java"]), lat))
    conn.commit(); conn.close()
    n = run(store.flag_citing_clusters(RK, ["src/tax/TaxService.java"], "stale"))
    assert n == 1
    assert json.loads(run(store.get_cluster(hit))["regen_reasons"]) == ["stale"]
    assert json.loads(run(store.get_cluster(miss))["regen_reasons"]) == []
    assert json.loads(run(store.get_cluster(lat))["regen_reasons"]) == []


def test_add_regen_reason_accumulates_conflict_ids(store):
    cid = _seed_cluster(store, slug="c", status="served")
    run(store.add_regen_reason(cid, "conflict", conflict_id=1))
    run(store.add_regen_reason(cid, "conflict", conflict_id=2))
    run(store.add_regen_reason(cid, "conflict", conflict_id=1))  # dedupe
    row = run(store.get_cluster(cid))
    assert json.loads(row["pending_conflict_ids"]) == [1, 2]


# ---------------------------------------------------------------------------
# Intake ledger primitives (§3.4) + GC (§9)
# ---------------------------------------------------------------------------

def _stage(store, n, rk=RK, cfg=None, start=0):
    rows = [{"event_id": f"e{start + i}", "repo_key": rk,
             "interaction_id": f"i{start + i}", "question": f"q {start + i}?",
             "session_id": "s1", "occurred_at": (NOW + timedelta(seconds=start + i)).isoformat()}
            for i in range(n)]
    return run(store.stage_intake(rows, cfg or CFG))


def test_stage_intake_idempotent(store):
    assert _stage(store, 3) == 3
    assert _stage(store, 3) == 0            # INSERT OR IGNORE on event_id
    assert len(run(store.pending_rows())) == 3


def test_pending_cap_drops_oldest(store):
    cfg = FaqConfig(max_pending_ledger_per_repo=5)
    _stage(store, 8, cfg=cfg)
    rows = run(store.pending_rows())
    assert len(rows) == 5
    assert rows[0]["event_id"] == "e3"      # oldest three shed (r4 #3 policy)


def test_gc_bounds_every_table_and_never_touches_live(store):
    cfg = FaqConfig(faq_runs_keep=2, merge_decisions_days=1,
                    intake_ledger_days=1, max_fingerprints_per_repo=100)
    served = _seed_cluster(store, slug="s", status="served")
    latent = _seed_cluster(store, slug="l", status="latent")
    conn = sqlite3.connect(store._db_path)
    old = (NOW - timedelta(days=5)).isoformat()
    for i in range(4):
        conn.execute("INSERT INTO faq_runs (run_id, config_json, started_at)"
                     " VALUES (?, '{}', ?)",
                     (f"r{i}", (NOW - timedelta(days=i)).isoformat()))
    conn.execute("INSERT INTO merge_decisions VALUES ('r0', ?, 0, '{}', 0, ?)", (RK, old))
    conn.execute(
        "INSERT INTO intake_ledger (event_id, repo_key, interaction_id, question,"
        " occurred_at, staged_at, status) VALUES ('old', ?, 'i', 'q', ?, ?, 'done')",
        (RK, old, old))
    conn.commit(); conn.close()
    stats = run(store.gc(cfg, NOW))
    conn = sqlite3.connect(store._db_path)
    assert conn.execute("SELECT COUNT(*) FROM faq_runs").fetchone()[0] <= 2
    assert conn.execute("SELECT COUNT(*) FROM merge_decisions").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM intake_ledger WHERE status='done'").fetchone()[0] == 0
    # GC never touches latent/served (§9 safety property):
    assert conn.execute("SELECT COUNT(*) FROM clusters WHERE id IN (?, ?)",
                        (served, latent)).fetchone()[0] == 2
    conn.close()
    assert isinstance(stats, dict)


def test_gc_failure_only_logs(store, monkeypatch):
    def boom(*a, **kw):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(store, "_gc_sync", boom)
    assert run(store.gc(CFG, NOW)) == {}    # never raises (§9)


def test_gc_idempotent(store):
    _seed_cluster(store, slug="x", status="latent")
    first = run(store.gc(CFG, NOW))
    second = run(store.gc(CFG, NOW))
    for k, v in second.items():
        if k in ("vacuumed",):
            continue
        assert v == 0 or v == first.get(k, 0) * 0  # nothing left to delete


# ---------------------------------------------------------------------------
# Runs + decisions (resume surface for §6 steps 0/2/3)
# ---------------------------------------------------------------------------

def test_run_reopen_and_decisions_idempotent(store):
    rid = run(store.open_run(None, "{}"))
    assert run(store.open_run(rid, "{}")) == rid          # reopen, not duplicate
    run(store.save_decisions(rid, RK, [{"action": "create_new_cluster"}]))
    run(store.save_decisions(rid, RK, [{"action": "create_new_cluster"}]))  # replay
    rows = run(store.unapplied_decisions(rid, RK))
    assert len(rows) == 1
    run(store.mark_decision_applied(rid, RK, 0))
    assert run(store.unapplied_decisions(rid, RK)) == []
    assert run(store.has_decisions(rid, RK)) is True


def test_scan_hwm_roundtrip(store):
    rid = run(store.open_run(None, "{}", scan_hwm=None))
    assert run(store.latest_scan_hwm()) is None
    run(store.advance_scan_hwm(rid, "2026-07-01T00:00:00+00:00"))
    assert run(store.latest_scan_hwm()) == "2026-07-01T00:00:00+00:00"


# ---------------------------------------------------------------------------
# S1R (codex review) regression tests — one per must-fix finding
# ---------------------------------------------------------------------------

def test_s1r1_decision_applied_atomically_with_effect(store):
    """Effect + ledger flip + applied=1 in ONE transaction: after the call, the
    decision is applied; replaying unapplied decisions finds nothing."""
    rid = run(store.open_run(None, "{}"))
    run(store.save_decisions(rid, RK, [{"action": "create_new_cluster"}]))
    _stage(store, 1)
    cid = run(store.create_cluster(
        RK, "atomic q?", question="atomic q?", event_id="e0", run_id=rid,
        now_iso=NOW.isoformat(), decision=(rid, RK, 0)))
    assert cid
    assert run(store.unapplied_decisions(rid, RK)) == []      # applied w/ effect
    assert len(run(store.pending_rows())) == 0                # ledger flipped too


def test_s1r2_publication_revalidates_stale_plan(store):
    from api.faq_store import PublicationConflict
    cfg = FaqConfig(served_limit=1)
    victim = _seed_cluster(store, slug="v", status="served", freshness=1.0)
    cand = _seed_cluster(store, slug="c", freshness=50.0, uniq=5)
    # Plan went stale: victim got pinned between planning and publication.
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET pinned = 1 WHERE id = ?", (victim,))
    conn.commit(); conn.close()
    with pytest.raises(PublicationConflict):
        _publish(store, cand, victim=victim, cfg=cfg)
    assert run(store.get_cluster(victim))["status"] == "served"  # untouched
    assert run(store.get_cluster(cand))["status"] == "latent"
    # Capacity check: promoting WITHOUT a victim into a full set also refuses.
    with pytest.raises(PublicationConflict):
        _publish(store, cand, cfg=cfg)


def test_s1r3_global_cap_reduces_row_count(store):
    cfg = FaqConfig(max_clusters_global=2)
    _seed_cluster(store, slug="s", status="served", freshness=9.0)
    _seed_cluster(store, slug="a", status="archived", freshness=0.0)
    _seed_cluster(store, slug="l1", status="latent", freshness=1.0)
    _seed_cluster(store, slug="l2", status="latent", freshness=5.0)
    stats = run(store.gc(cfg, NOW))
    conn = sqlite3.connect(store._db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT slug, status FROM clusters").fetchall()
    conn.close()
    assert len(rows) == 2                                     # hard bound holds
    kept = {r["slug"] for r in rows}
    assert kept == {"s", "l2"}   # served kept; archived deleted first; weakest latent dropped
    assert stats.get("global_cap_deleted", 0) == 2


def test_s1r4_create_cluster_with_owned_hash_attaches_instead(store):
    a = _mk_cluster(store, q="same question?")
    b = run(store.create_cluster(
        RK, "different canonical", question="SAME   question?",  # same hash
        event_id=None, run_id="r1", now_iso=NOW.isoformat()))
    assert b == a                                             # no orphan cluster
    conn = sqlite3.connect(store._db_path)
    assert conn.execute("SELECT COUNT(*) FROM clusters").fetchone()[0] == 1
    assert conn.execute("SELECT count FROM variants").fetchone()[0] == 2
    conn.close()


def test_s1r4_attach_variant_respects_hash_owner(store):
    owner = _mk_cluster(store, q="owned q?")
    other = _mk_cluster(store, q="other q?", canonical="other q?")
    got = run(store.attach_variant(
        other, RK, "owned Q?",                                # hash owned by `owner`
        event_id=None, run_id="r1", now_iso=NOW.isoformat()))
    assert got == owner                                       # applied to owner
    v = run(store.lookup_variant(RK, question_hash("owned q?")))
    assert v["cluster_id"] == owner and v["count"] == 2


def test_s1r5_revival_cancels_tombstone(store):
    cid = _mk_cluster(store)
    slug = run(store.get_cluster(cid))["slug"]
    path = f"modules/prelude-faq/pages/{slug}.md"
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET status='archived' WHERE id=?", (cid,))
    conn.execute("INSERT INTO tombstones VALUES (?, ?, ?, ?)",
                 (RK, path, NOW.isoformat(),
                  (NOW + timedelta(hours=48)).isoformat()))
    conn.commit(); conn.close()
    run(store.stage_intake([{"event_id": "e9", "repo_key": RK,
                             "interaction_id": "i9",
                             "question": "How is tax computed?",
                             "occurred_at": NOW.isoformat()}], CFG))
    run(store.bump_variant(
        RK, question_hash("How is tax computed?"), event_id="e9", run_id="r9",
        now_iso=NOW.isoformat(), norm_text="x", question="x"))
    assert path not in run(store.live_tombstone_paths(RK))
    # Claim-first replay guard (S2R #2): a second bump on the SAME event is a
    # no-op — the ledger row is already done, so no double count.
    before = run(store.lookup_variant(RK, question_hash("How is tax computed?")))
    run(store.bump_variant(
        RK, question_hash("How is tax computed?"), event_id="e9", run_id="r9",
        now_iso=NOW.isoformat(), norm_text="x", question="x"))
    after = run(store.lookup_variant(RK, question_hash("How is tax computed?")))
    assert after["count"] == before["count"]


def test_s1r6_eviction_always_tombstones_derived_path(store):
    cand = _seed_cluster(store, slug="cand2", freshness=20.0, uniq=3)
    victim = _seed_cluster(store, slug="victim2", status="served", freshness=1.0)
    _publish(store, cand, victim=victim)                      # no path passed
    assert "modules/prelude-faq/pages/victim2.md" in \
        run(store.live_tombstone_paths(RK))


def test_s1r9_first_variant_text_preserved_by_trim(store):
    cfg = FaqConfig(variants_per_cluster=2)
    cid = _mk_cluster(store, q="first phrasing?")
    conn = sqlite3.connect(store._db_path)
    for i in range(3):
        conn.execute(
            "INSERT INTO variants (repo_key, text_hash, norm_text, cluster_id,"
            " question, count, first_seen, last_seen)"
            " VALUES (?, ?, ?, ?, ?, 100, ?, ?)",
            (RK, f"h{i}", f"n{i}", cid, f"q{i}",
             (NOW + timedelta(days=i + 1)).isoformat(),
             (NOW + timedelta(days=i + 1)).isoformat()))
    conn.commit(); conn.close()
    run(store.gc(cfg, NOW))
    conn = sqlite3.connect(store._db_path)
    conn.row_factory = sqlite3.Row
    first = conn.execute(
        "SELECT question FROM variants WHERE cluster_id = ?"
        " ORDER BY first_seen ASC LIMIT 1", (cid,)).fetchone()
    conn.close()
    assert first["question"] is not None                      # earliest kept


def test_s1r10_clear_conflict_state(store):
    cid = _seed_cluster(store, slug="cc", status="served")
    run(store.add_regen_reason(cid, "conflict", conflict_id=1))
    run(store.add_regen_reason(cid, "conflict", conflict_id=2))
    run(store.clear_conflict_state(cid, [1]))
    row = run(store.get_cluster(cid))
    assert json.loads(row["pending_conflict_ids"]) == [2]
    assert "conflict" in json.loads(row["regen_reasons"])     # still pending #2
    run(store.clear_conflict_state(cid, [2]))
    row = run(store.get_cluster(cid))
    assert json.loads(row["pending_conflict_ids"]) == []
    assert json.loads(row["regen_reasons"]) == []             # cleared with last


def test_s1r11_ttl_boundary_inclusive(store):
    exactly = (NOW - timedelta(days=CFG.latent_ttl_days)).isoformat()
    cid = _seed_cluster(store, slug="edge", freshness=1.0, last_seen=exactly)
    res = run(store.run_state_machine(RK, CFG, NOW))
    assert cid in res.archived                                # cold ≥ TTL archives


def test_publication_clears_conflict_ids_compare_and_clear(store):
    cid = _seed_cluster(store, slug="pc", status="served", freshness=9.0)
    run(store.add_regen_reason(cid, "conflict", conflict_id=5))
    run(store.add_regen_reason(cid, "conflict", conflict_id=6))
    _publish(store, cid, cleared=("conflict",), cleared_cids=(5,))
    row = run(store.get_cluster(cid))
    assert json.loads(row["pending_conflict_ids"]) == [6]     # 6 arrived later


def test_route1_respects_failed_gen_cooldown(store):
    """LIFE finding: a hot cluster that keeps failing the citation gate must
    not re-enter the Route-1 admission plan within the cooldown window."""
    hot_failed = _seed_cluster(
        store, slug="hot-unanswerable", freshness=20.0, uniq=4,
        last_gen_attempt_at=(NOW - timedelta(hours=6)).isoformat())
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET failed_regens=3 WHERE id=?", (hot_failed,))
    conn.commit(); conn.close()
    fresh_hot = _seed_cluster(store, slug="fresh-hot", freshness=15.0, uniq=3)
    plan = _admissions(store)
    ids = [c.cluster_id for c in plan]
    assert hot_failed not in ids            # cooldown holds
    assert fresh_hot in ids                 # untainted candidate unaffected
    # After the tiered cooldown expires it may retry (failed_regens=3 → 5d).
    from api.faq_store import retry_cooldown_days
    cd = retry_cooldown_days(3, CFG)
    conn = sqlite3.connect(store._db_path)
    conn.execute(
        "UPDATE clusters SET last_gen_attempt_at=? WHERE id=?",
        ((NOW - timedelta(days=cd + 1)).isoformat(), hot_failed))
    conn.commit(); conn.close()
    assert hot_failed in [c.cluster_id for c in _admissions(store)]


def test_retry_cooldown_tiered_and_giveup(store):
    """Backoff schedule [1,1,5]: retry after 1d/1d/5d for failures 1/2/3, then
    GIVE UP (no retry) from the 4th failure — bounded quota on dead questions."""
    from api.faq_store import retry_cooldown_days, in_retry_cooldown
    assert retry_cooldown_days(1, CFG) == 1
    assert retry_cooldown_days(2, CFG) == 1
    assert retry_cooldown_days(3, CFG) == 5
    assert retry_cooldown_days(4, CFG) is None          # exhausted → give up
    assert retry_cooldown_days(0, CFG) == 1             # attempt w/o count → tier 1
    two_days = (NOW - timedelta(days=2)).isoformat()
    assert not in_retry_cooldown(two_days, 1, CFG, NOW)  # 2d ago > 1d tier → free
    assert in_retry_cooldown(two_days, 3, CFG, NOW)      # tier 5d → still cooling
    assert in_retry_cooldown(two_days, 4, CFG, NOW)      # given up → held
    assert not in_retry_cooldown(None, 9, CFG, NOW)      # no attempt → free


def test_cap_shrink_demotes_weakest_first_in_order(store):
    """codex report-review #10: the D3.4 cap-shrink fix must be pinned on
    IDENTITY and ORDER, not just the final count — weakest freshness demoted
    first (last_seen tie-break), pinned and in-grace members protected even
    when that leaves a logged overage."""
    from datetime import timedelta
    cfg = FaqConfig(served_limit=2, topup_enabled=False)
    weakest = _seed_cluster(store, slug="w1", status="served", freshness=1.0)
    weak2 = _seed_cluster(store, slug="w2", status="served", freshness=2.0)
    mid = _seed_cluster(store, slug="m", status="served", freshness=5.0)
    strong = _seed_cluster(store, slug="s", status="served", freshness=9.0)
    protected_pin = _seed_cluster(store, slug="p", status="served",
                                  freshness=0.5, pinned=1)
    protected_grace = _seed_cluster(
        store, slug="g", status="served", freshness=0.1,
        grace_until=(NOW + timedelta(days=7)).isoformat())
    res = run(store.run_state_machine(RK, cfg, NOW))
    # 6 served, limit 2 → excess 4; only 4 evictable → all demoted,
    # weakest-first ORDER recorded in cap_evicted.
    assert res.cap_evicted == [weakest, weak2, mid, strong]
    conn = sqlite3.connect(store._db_path)
    conn.row_factory = sqlite3.Row
    statuses = {r["id"]: r["status"] for r in
                conn.execute("SELECT id, status FROM clusters").fetchall()}
    tombs = {r["page_path"] for r in
             conn.execute("SELECT page_path FROM tombstones").fetchall()}
    conn.close()
    # protected members survive over-cap (2 pinned/grace remain served)
    assert statuses[protected_pin] == statuses[protected_grace] == "served"
    for cid in (weakest, weak2, mid, strong):
        assert statuses[cid] == "latent"
    assert {"modules/prelude-faq/pages/w1.md",
            "modules/prelude-faq/pages/w2.md",
            "modules/prelude-faq/pages/m.md",
            "modules/prelude-faq/pages/s.md"} <= tombs


def test_init_sweeps_fk_orphans(tmp_path):
    """LIFE P2 live finding: an out-of-band writer (no PRAGMA foreign_keys)
    left variants/daily_signals rows pointing at deleted clusters; nightly
    recompute then failed the repo forever with 'FOREIGN KEY constraint
    failed'. Store init must repair idempotently."""
    db = str(tmp_path / "faq.db")
    s1 = FAQStore(db_path=db)
    cid = _mk_cluster(s1)
    # Simulate the offender: raw connection, FK enforcement OFF.
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO daily_signals (cluster_id, day, q_count,"
                 " uniq_sessions) VALUES (?, '2026-07-01', 3, 1)", (cid,))
    conn.execute("DELETE FROM clusters WHERE id = ?", (cid,))   # no CASCADE
    conn.commit()
    orphans = conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()
    assert orphans, "fixture must actually create orphans"
    FAQStore(db_path=db)                       # re-init → sweep
    conn = sqlite3.connect(db)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT COUNT(*) FROM variants").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM daily_signals").fetchone()[0] == 0
    conn.close()


def test_dual_margin_ratio_and_absolute_bite_independently(store):
    """codex P2-report review #4: at victim=10 both thresholds coincide at 11,
    so the old test never proved the margins are INDEPENDENT. High-freshness
    victim → the ×1.10 ratio is the binding constraint; low-freshness victim
    → the +1.0 absolute margin is. Each must reject on its own."""
    cfg = FaqConfig(served_limit=1, topup_enabled=False)
    # RATIO bites: victim 20 → ratio needs ≥22, absolute needs ≥21.
    victim = _seed_cluster(store, slug="strong-victim", status="served",
                           freshness=20.0)
    cand = _seed_cluster(store, slug="cand-a", freshness=21.5, uniq=2)
    assert _admissions(store, cfg) == []          # 21.5 ≥ 21 but < 22 → ratio rejects
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET freshness = 22.0 WHERE id = ?", (cand,))
    conn.commit(); conn.close()
    plan = _admissions(store, cfg)
    assert len(plan) == 1 and plan[0].victim_id == victim
    # ABSOLUTE bites: victim 2 → ratio needs ≥2.2, absolute needs ≥3.0.
    # (Route-1 gate needs candidate freshness ≥ 8 anyway, so exercise the
    # margin arithmetic with gate-passing numbers via a weak victim: victim 8
    # → ratio 8.8, absolute 9.0 → 8.9 rejected ONLY by the absolute margin.)
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET freshness = 8.0 WHERE id = ?", (victim,))
    conn.execute("UPDATE clusters SET freshness = 8.9 WHERE id = ?", (cand,))
    conn.commit(); conn.close()
    assert _admissions(store, cfg) == []          # 8.9 ≥ 8.8 but < 9.0 → absolute rejects
    conn = sqlite3.connect(store._db_path)
    conn.execute("UPDATE clusters SET freshness = 9.05 WHERE id = ?", (cand,))
    conn.commit(); conn.close()
    plan = _admissions(store, cfg)
    assert len(plan) == 1 and plan[0].victim_id == victim

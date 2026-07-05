"""S3 tests — bounded merge: prompt build, decision persist/apply, no-tools call.

Contract: docs/FAQ_DESIGN.md §6 steps 2-3, §7.1. The LLM is faked at the
faq_merge.call_llm seam (module-level patch) — the autouse conftest fixture
already disarms api.wiki_llm.call_llm, so any leak through the real path
explodes loudly.
"""
import json
from datetime import datetime, timezone

import pytest

import api.faq_merge as faq_merge
from api.faq_merge import (
    _build_prompt,
    _validate_decisions,
    apply_decisions,
    build_cluster_index,
    run_merge_for_repo,
)
from api.faq_store import FaqConfig, FAQStore, question_hash

pytestmark = pytest.mark.integration

RK = "github__acme__shop__b-0011223344556677__en"
NOW = datetime(2026, 7, 3, 12, 0, 0, tzinfo=timezone.utc)
CFG = FaqConfig()


@pytest.fixture
def fstore(tmp_path):
    return FAQStore(db_path=str(tmp_path / "faq.db"))


def _row(eid, question, rk=RK):
    return {"event_id": eid, "repo_key": rk, "interaction_id": f"i-{eid}",
            "question": question, "session_id": "s1",
            "occurred_at": NOW.isoformat()}


async def _stage(fstore, rows):
    await fstore.stage_intake(rows, CFG)


def _fake_llm(decisions):
    """Return an async call_llm stub emitting the given decisions; records
    calls + kwargs for assertions."""
    calls = []

    async def fake(provider, model, prompt, cwd=None, effort=None,
                   allowed_tools=None):
        calls.append({"prompt": prompt, "cwd": cwd,
                      "allowed_tools": allowed_tools})
        return json.dumps({"decisions": decisions})

    fake.calls = calls
    return fake


# ---------------------------------------------------------------------------
# Prompt build + validation (pure)
# ---------------------------------------------------------------------------

def test_build_prompt_bounded_defers_overflow():
    # NB: the template alone renders ~3.0k chars (grew at cc06aa7); the cap
    # must exceed it for anything to fit (an install misconfiguring the cap
    # below template size simply defers everything — bounded, never over-cap).
    cfg = FaqConfig(max_merge_prompt_chars=4500)
    questions = [_row(f"e{i}", f"question number {i} " + "x" * 200)
                 for i in range(10)]
    prompt, included, oversized = _build_prompt(RK, questions, [], cfg)
    assert 0 < len(included) < 10          # overflow deferred, not dropped
    assert oversized == []
    assert len(prompt) <= cfg.max_merge_prompt_chars   # cap ENFORCED (S3R #1)
    assert RK in prompt
    assert "question number 0" in prompt


def test_build_prompt_shrinks_huge_cluster_index():
    cfg = FaqConfig(max_merge_prompt_chars=4000)
    index = [{"cluster_id": f"c{i}", "canonical": "q" * 150,
              "status": "latent", "relevant_pages": [], "freshness": 1.0}
             for i in range(500)]
    prompt, included, oversized = _build_prompt(
        RK, [_row("e1", "small q?")], index, cfg)
    assert included and len(prompt) <= cfg.max_merge_prompt_chars  # S3R #1


def test_build_prompt_oversized_question_isolated():
    cfg = FaqConfig(max_merge_prompt_chars=3200)
    questions = [_row("big", "x" * 5000), _row("ok", "normal question?")]
    prompt, included, oversized = _build_prompt(RK, questions, [], cfg)
    assert [q["event_id"] for q in oversized] == ["big"]
    assert [q["event_id"] for q in included] == ["ok"]
    assert len(prompt) <= cfg.max_merge_prompt_chars


def test_validate_decisions_filters_garbage():
    raw = {"decisions": [
        {"action": "create_new_cluster", "question_id": "e1",
         "canonical_question": "q?"},
        {"action": "not_a_real_action", "question_id": "e2"},
        {"action": "merge_into_existing_cluster"},          # no question_id
        "not a dict",
    ]}
    out = _validate_decisions(raw)
    assert len(out) == 1 and out[0]["question_id"] == "e1"
    with pytest.raises(ValueError):
        _validate_decisions({"nope": []})


async def test_cluster_index_excludes_archived(fstore):
    from api.job_model import now_aware
    a = await fstore.create_cluster(RK, "kept?", question="kept?",
                                    event_id=None, run_id="r",
                                    now_iso=now_aware().isoformat())
    b = await fstore.create_cluster(RK, "gone?", question="gone?",
                                    event_id=None, run_id="r",
                                    now_iso=now_aware().isoformat())
    import sqlite3
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET status='archived' WHERE id=?", (b,))
    conn.commit(); conn.close()
    idx = await build_cluster_index(fstore, RK)
    assert [c["cluster_id"] for c in idx] == [a]


# ---------------------------------------------------------------------------
# run_merge_for_repo — no-tools call, persist-first, resume skip
# ---------------------------------------------------------------------------

async def test_merge_calls_llm_with_no_tools_and_scratch_cwd(fstore, monkeypatch):
    rows = [_row("e1", "How does auth work?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    fake = _fake_llm([{"action": "create_new_cluster", "question_id": "e1",
                       "canonical_question": "How does auth work?"}])
    monkeypatch.setattr(faq_merge, "call_llm", fake)
    stats = await run_merge_for_repo(fstore, RK, rows, CFG, run_id=rid,
                                     provider="claude-code-subscription")
    assert stats["llm_called"] == 1 and stats["applied"] == 1
    call = fake.calls[0]
    assert call["allowed_tools"] == []          # §7.1: TRUE no-tools mode
    assert call["cwd"] and "prelude-faq-merge-" in call["cwd"]  # scratch, not None
    # Effect landed: cluster exists, ledger consumed, decision applied.
    assert len(await fstore.list_clusters(RK, "latent")) == 1
    assert await fstore.pending_rows() == []
    assert await fstore.unapplied_decisions(rid, RK) == []


async def test_merge_resume_skips_llm_when_decisions_persisted(fstore, monkeypatch):
    rows = [_row("e1", "q?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "create_new_cluster", "question_id": "e1",
         "canonical_question": "q?"}])

    async def explode(*a, **kw):
        raise AssertionError("LLM must not be called on resume")
    monkeypatch.setattr(faq_merge, "call_llm", explode)
    stats = await run_merge_for_repo(fstore, RK, rows, CFG, run_id=rid,
                                     provider="claude-code-subscription")
    assert stats["llm_called"] == 0 and stats["applied"] == 1


async def test_merge_no_pending_rows_no_llm(fstore, monkeypatch):
    rid = await fstore.open_run(None, "{}")

    async def explode(*a, **kw):
        raise AssertionError("no questions → no LLM")
    monkeypatch.setattr(faq_merge, "call_llm", explode)
    stats = await run_merge_for_repo(fstore, RK, [], CFG, run_id=rid,
                                     provider="claude-code-subscription")
    assert stats == {"llm_called": 0, "decisions": 0, "applied": 0,
                     "skipped": 0, "deferred": 0, "oversized": 0}


# ---------------------------------------------------------------------------
# apply_decisions — the three actions + idempotency + containment
# ---------------------------------------------------------------------------

async def test_apply_all_three_actions(fstore):
    from api.job_model import now_aware
    existing = await fstore.create_cluster(
        RK, "How is tax computed?", question="How is tax computed?",
        event_id=None, run_id="seed", now_iso=now_aware().isoformat())
    rows = [_row("e1", "how do taxes get calculated?"),
            _row("e2", "How do I debug a failing tax rate?"),
            _row("e3", "Where are refunds handled?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "merge_into_existing_cluster", "question_id": "e1",
         "cluster_id": existing},
        {"action": "related_not_duplicate", "question_id": "e2",
         "cluster_id": existing,
         "canonical_question": "How do I debug a failing tax rate?"},
        {"action": "create_new_cluster", "question_id": "e3",
         "canonical_question": "Where are refunds handled?"},
    ])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 3
    # merge: variant attached to existing
    v = await fstore.lookup_variant(RK, question_hash("how do taxes get calculated?"))
    assert v["cluster_id"] == existing
    # related: new cluster + symmetric linkage
    clusters = {c["canonical"]: c for c in await fstore.list_clusters(RK)}
    rel = clusters["How do I debug a failing tax rate?"]
    assert existing in json.loads(rel["related_ids"])
    ex_row = await fstore.get_cluster(existing)
    assert rel["id"] in json.loads(ex_row["related_ids"])
    # create: third cluster exists; every ledger row consumed
    assert "Where are refunds handled?" in clusters
    assert await fstore.pending_rows() == []
    # Idempotent replay: nothing unapplied, so re-running changes nothing.
    stats2 = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats2 == {"decisions": 0, "applied": 0, "skipped": 0}
    assert v["count"] == (await fstore.lookup_variant(
        RK, question_hash("how do taxes get calculated?")))["count"]


async def test_apply_unknown_cluster_degrades_to_create(fstore):
    rows = [_row("e1", "orphan merge target?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "merge_into_existing_cluster", "question_id": "e1",
         "cluster_id": "no-such-cluster"}])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 1
    assert len(await fstore.list_clusters(RK, "latent")) == 1  # created instead


async def test_apply_hallucinated_question_id_noops(fstore):
    rows = [_row("e1", "real question?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "create_new_cluster", "question_id": "hallucinated",
         "canonical_question": "?"}])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["skipped"] == 1 and stats["applied"] == 0
    assert await fstore.unapplied_decisions(rid, RK) == []   # can't retry forever
    assert len(await fstore.pending_rows()) == 1             # real row untouched


async def test_merge_oversized_question_consumed_not_retried(fstore, monkeypatch):
    cfg = FaqConfig(max_merge_prompt_chars=3200)
    rows = [_row("big", "x" * 5000)]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")

    async def explode(*a, **kw):
        raise AssertionError("nothing fits → no LLM call")
    monkeypatch.setattr(faq_merge, "call_llm", explode)
    stats = await run_merge_for_repo(fstore, RK, rows, cfg, run_id=rid,
                                     provider="claude-code-subscription")
    assert stats["oversized"] == 1 and stats["llm_called"] == 0
    assert await fstore.pending_rows() == []                # consumed (S3R #1)


async def test_merge_empty_batch_checkpoint_skips_resume_llm(fstore, monkeypatch):
    rows = [_row("e1", "q?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    fake = _fake_llm([])                                    # model returns {}
    monkeypatch.setattr(faq_merge, "call_llm", fake)
    stats = await run_merge_for_repo(fstore, RK, rows, CFG, run_id=rid,
                                     provider="claude-code-subscription")
    assert stats["llm_called"] == 1

    async def explode(*a, **kw):
        raise AssertionError("resume must not re-ask the LLM (S3R #3)")
    monkeypatch.setattr(faq_merge, "call_llm", explode)
    stats2 = await run_merge_for_repo(fstore, RK, rows, CFG, run_id=rid,
                                      provider="claude-code-subscription")
    assert stats2["llm_called"] == 0                        # checkpoint held
    assert len(await fstore.pending_rows()) == 1            # q stays pending


async def test_apply_rejects_foreign_and_archived_targets(fstore):
    from api.job_model import now_aware
    other_rk = "github__acme__billing__b-8899aabbccddeeff__en"
    foreign = await fstore.create_cluster(
        other_rk, "foreign?", question="foreign?", event_id=None,
        run_id="seed", now_iso=now_aware().isoformat())
    archived = await fstore.create_cluster(
        RK, "archived?", question="archived?", event_id=None,
        run_id="seed", now_iso=now_aware().isoformat())
    import sqlite3
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET status='archived' WHERE id=?", (archived,))
    conn.commit(); conn.close()
    rows = [_row("e1", "goes to foreign?"), _row("e2", "goes to archived?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "merge_into_existing_cluster", "question_id": "e1",
         "cluster_id": foreign},
        {"action": "merge_into_existing_cluster", "question_id": "e2",
         "cluster_id": archived}])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 2
    # Both degraded to create IN THIS REPO (S3R #2): repo isolation held,
    # archived stayed archived (revival is exact-fingerprint-only).
    assert len(await fstore.list_clusters(RK, "latent")) == 2
    assert (await fstore.get_cluster(foreign))["repo_key"] == other_rk
    v = await fstore.lookup_variant(other_rk, question_hash("goes to foreign?"))
    assert v is None                                        # nothing leaked
    assert (await fstore.get_cluster(archived))["status"] == "archived"


async def test_apply_duplicate_question_id_applies_once(fstore):
    rows = [_row("e1", "asked twice in decisions?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "create_new_cluster", "question_id": "e1",
         "canonical_question": "asked twice in decisions?"},
        {"action": "merge_into_existing_cluster", "question_id": "e1",
         "cluster_id": "whatever"}])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 1 and stats["skipped"] == 1
    v = await fstore.lookup_variant(RK, question_hash("asked twice in decisions?"))
    assert v["count"] == 1                                   # no double count

# ---------------------------------------------------------------------------
# English-only archive HARD guard (codex report-review #6): prompt-level
# question_en is no longer the only line of defense.
# ---------------------------------------------------------------------------

async def test_store_guard_rejects_cjk_display(fstore):
    from api.job_model import now_aware
    with pytest.raises(ValueError, match="English-only"):
        await fstore.create_cluster(
            RK, "过期怎么检查?", question="过期怎么检查?",
            event_id=None, run_id="seed", now_iso=now_aware().isoformat())
    cid = await fstore.create_cluster(
        RK, "How is expiry checked?", question="How is expiry checked?",
        event_id=None, run_id="seed", now_iso=now_aware().isoformat())
    with pytest.raises(ValueError, match="English-only"):
        await fstore.attach_variant(cid, RK, "登录时检查吗?", event_id=None,
                                    run_id="r1",
                                    now_iso=now_aware().isoformat())
    # English display for a raw-CJK phrasing is the SUPPORTED path
    await fstore.attach_variant(cid, RK, "登录时检查吗?", event_id=None,
                                run_id="r1", now_iso=now_aware().isoformat(),
                                display_question="Is it checked at login?")
    assert "Is it checked at login?" in await fstore.variant_texts(cid)


async def test_apply_cjk_without_question_en_stays_pending(fstore):
    """LLM broke the question_en contract on a Chinese question → decision
    lands in the containment path: no cluster, ledger stays pending, and the
    question is re-judged by a fresh LLM call next run."""
    rows = [_row("e1", "访客账号过期是登录时检查还是定时任务?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "create_new_cluster", "question_id": "e1",
         "canonical_question": "访客账号过期是登录时检查还是定时任务?"},
    ])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 0 and stats["skipped"] == 1
    assert await fstore.list_clusters(RK) == []
    assert [r["event_id"] for r in await fstore.pending_rows()] == ["e1"]


async def test_apply_prefers_english_candidate_for_canonical(fstore):
    """A Chinese canonical_question with a good question_en must not fail the
    decision — the English candidate wins for canonical AND display."""
    rows = [_row("e1", "访客账号过期是怎么执行的?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "create_new_cluster", "question_id": "e1",
         "canonical_question": "访客账号过期是怎么执行的?",
         "question_en": "How is guest account expiration enforced?"},
    ])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 1
    clusters = await fstore.list_clusters(RK)
    assert [c["canonical"] for c in clusters] == \
        ["How is guest account expiration enforced?"]
    assert clusters[0]["slug"].startswith("how-is-guest")   # no "question N"
    texts = await fstore.variant_texts(clusters[0]["id"])
    assert texts == ["How is guest account expiration enforced?"]


async def test_apply_english_raw_without_question_en_still_applies(fstore):
    """Regression: English questions predate the question_en contract —
    missing question_en on an English raw must keep working."""
    rows = [_row("e1", "Where are refunds handled?")]
    await _stage(fstore, rows)
    rid = await fstore.open_run(None, "{}")
    await fstore.save_decisions(rid, RK, [
        {"action": "create_new_cluster", "question_id": "e1"},
    ])
    stats = await apply_decisions(fstore, RK, rid, rows, CFG)
    assert stats["applied"] == 1
    assert [c["canonical"] for c in await fstore.list_clusters(RK)] == \
        ["Where are refunds handled?"]

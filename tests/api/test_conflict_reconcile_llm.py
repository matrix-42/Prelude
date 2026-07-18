"""Tests for the NEW Phase-4 (store leases) + Phase-5 (LLM verify/fix)
conflict-reconcile machinery.

Part A — `JobStore` lease methods (`claim_conflict`, `release_conflict_lease`,
`recover_stale_leases`).

Part B — the LLM verify/fix pass of
`api.jobs.conflict_reconcile.handle_conflict_reconcile`. The wiki context is
controlled by monkeypatching `_wiki_context` to return a real storage_dir
(under the tmp wiki root) with `repo_path=None, baseline=None`. Pages are
written/read through `wiki_storage._resolve_multi_page_path` / `read_page` so
the handler's atomic write lands exactly where `read_page` reads. The LLM is
the `llm_stub` fixture armed with verdict JSON.

Mirrors the style of `test_conflict_reconcile.py`. No real LLM, no real
network.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import timedelta

import pytest

from api import wiki_storage
from api.conflict_model import ConflictStatus
from api.job_model import (
    JobType,
    Priority,
    RateLimitError,
    TriggerType,
    make_repo_key,
    now_aware,
)
from api.job_store import SENTINEL_CONFLICT_REPO_KEY, JobStore


pytestmark = pytest.mark.api


PROVIDER = "claude-code-subscription"
# A real 5-part key string; _wiki_context is monkeypatched so only validity
# (and stable identity for the ctx cache) matters.
REPO = make_repo_key("local", "alice", "myrepo", "en", branch="main")
OWNER, REPONAME, RTYPE, LANG, BRANCH = "alice", "myrepo", "local", "en", "main"


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Direct-sqlite helpers (mirrors test_conflict_reconcile.py).
# ---------------------------------------------------------------------------

def _raw(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _conflict_row(db_path, conflict_id):
    conn = _raw(db_path)
    try:
        return conn.execute(
            "SELECT status, processing_job_id, processing_started_at, "
            "last_processed_at, last_checked_page_hash, resolution "
            "FROM wiki_conflicts WHERE id=?",
            (conflict_id,),
        ).fetchone()
    finally:
        conn.close()


def _events(db_path, conflict_id):
    conn = _raw(db_path)
    try:
        return conn.execute(
            "SELECT kind, payload FROM wiki_conflict_events "
            "WHERE conflict_id=? ORDER BY id",
            (conflict_id,),
        ).fetchall()
    finally:
        conn.close()


def _age_processing_started(db_path, conflict_id, *, seconds_ago: int):
    """Push a row's processing_started_at into the past (stale-lease setup)."""
    old = (now_aware() - timedelta(seconds=seconds_ago)).isoformat()
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE wiki_conflicts SET processing_started_at=? WHERE id=?",
            (old, conflict_id),
        )
        conn.commit()
    finally:
        conn.close()


async def _make_pending(store, *, repo=REPO, page="page-one", claim="claim",
                        ref="ref"):
    c, _ = await store.report_conflict(
        repo_key=repo, page_id=page, wiki_claim=claim, source_ref=ref,
    )
    return c


# ===========================================================================
# Part A — Phase 4 store leases
# ===========================================================================

# --- claim_conflict -------------------------------------------------------

async def test_claim_pending_succeeds_and_sets_lease(store, db_path):
    c = await _make_pending(store)
    ok = await store.claim_conflict(c.id, job_id="job-1")
    assert ok is True

    row = _conflict_row(db_path, c.id)
    assert row["status"] == ConflictStatus.PROCESSING.value
    assert row["processing_job_id"] == "job-1"
    assert row["processing_started_at"] is not None


async def test_claim_writes_leased_event(store, db_path):
    c = await _make_pending(store)
    await store.claim_conflict(c.id, job_id="job-1")
    kinds = [e["kind"] for e in _events(db_path, c.id)]
    assert "leased" in kinds


async def test_second_claim_while_fresh_returns_false(store, db_path):
    c = await _make_pending(store)
    assert await store.claim_conflict(c.id, job_id="job-1") is True
    # Still 'processing' with a FRESH lease -> a second claim is rejected.
    assert await store.claim_conflict(c.id, job_id="job-2") is False
    # The first leaseholder's identity is preserved.
    row = _conflict_row(db_path, c.id)
    assert row["processing_job_id"] == "job-1"


async def test_claim_stale_lease_via_stale_after_zero(store, db_path):
    c = await _make_pending(store)
    assert await store.claim_conflict(c.id, job_id="job-1") is True
    # stale_after_s=0 makes the existing (just-set) lease immediately stale,
    # so a re-claim succeeds and takes over the lease.
    assert await store.claim_conflict(
        c.id, job_id="job-2", stale_after_s=0) is True
    row = _conflict_row(db_path, c.id)
    assert row["processing_job_id"] == "job-2"


async def test_claim_stale_lease_via_aged_row(store, db_path):
    c = await _make_pending(store)
    assert await store.claim_conflict(c.id, job_id="job-1") is True
    # Age the lease far into the past; a default-cutoff re-claim succeeds.
    _age_processing_started(db_path, c.id, seconds_ago=3600)
    assert await store.claim_conflict(c.id, job_id="job-2") is True
    row = _conflict_row(db_path, c.id)
    assert row["processing_job_id"] == "job-2"


async def test_claim_unknown_id_returns_false(store):
    assert await store.claim_conflict(999999, job_id="job-x") is False


# --- release_conflict_lease -----------------------------------------------

async def test_release_returns_processing_to_pending(store, db_path):
    c = await _make_pending(store)
    await store.claim_conflict(c.id, job_id="job-1")
    await store.release_conflict_lease(c.id)
    row = _conflict_row(db_path, c.id)
    assert row["status"] == ConflictStatus.PENDING.value
    assert row["processing_job_id"] is None
    assert row["processing_started_at"] is None


async def test_release_accepts_status_enum(store, db_path):
    c = await _make_pending(store)
    await store.claim_conflict(c.id, job_id="job-1")
    await store.release_conflict_lease(c.id, to_status=ConflictStatus.DEFERRED)
    assert _conflict_row(db_path, c.id)["status"] \
        == ConflictStatus.DEFERRED.value


async def test_release_accepts_raw_string_status(store, db_path):
    c = await _make_pending(store)
    await store.claim_conflict(c.id, job_id="job-1")
    await store.release_conflict_lease(c.id, to_status="deferred")
    assert _conflict_row(db_path, c.id)["status"] \
        == ConflictStatus.DEFERRED.value


async def test_release_is_noop_on_pending_row(store, db_path):
    """A row not in 'processing' is untouched by release."""
    c = await _make_pending(store)  # still pending, no lease
    await store.release_conflict_lease(c.id)
    assert _conflict_row(db_path, c.id)["status"] \
        == ConflictStatus.PENDING.value


async def test_release_is_noop_on_terminal_row(store, db_path):
    c = await _make_pending(store)
    await store.resolve_conflict(
        c.id, status=ConflictStatus.RESOLVED_FIXED)
    await store.release_conflict_lease(c.id)
    # Terminal status survives the no-op release.
    assert _conflict_row(db_path, c.id)["status"] \
        == ConflictStatus.RESOLVED_FIXED.value


# --- recover_stale_leases -------------------------------------------------

async def test_recover_resets_stale_processing(store, db_path):
    c = await _make_pending(store)
    await store.claim_conflict(c.id, job_id="job-1")
    _age_processing_started(db_path, c.id, seconds_ago=3600)
    n = await store.recover_stale_leases()
    assert n == 1
    assert _conflict_row(db_path, c.id)["status"] \
        == ConflictStatus.PENDING.value


async def test_recover_leaves_fresh_lease_untouched(store, db_path):
    c = await _make_pending(store)
    await store.claim_conflict(c.id, job_id="job-1")
    # Fresh lease (just set) is younger than the cutoff -> untouched.
    n = await store.recover_stale_leases()
    assert n == 0
    row = _conflict_row(db_path, c.id)
    assert row["status"] == ConflictStatus.PROCESSING.value
    assert row["processing_job_id"] == "job-1"


async def test_recover_counts_only_processing_rows(store, db_path):
    fresh = await _make_pending(store, page="page-fresh", claim="cf", ref="rf")
    stale = await _make_pending(store, page="page-stale", claim="cs", ref="rs")
    pend = await _make_pending(store, page="page-pend", claim="cp", ref="rp")

    await store.claim_conflict(fresh.id, job_id="j-fresh")
    await store.claim_conflict(stale.id, job_id="j-stale")
    _age_processing_started(db_path, stale.id, seconds_ago=7200)
    # `pend` stays pending; it must not be counted/changed.

    n = await store.recover_stale_leases(stale_after_s=1800)
    assert n == 1
    assert _conflict_row(db_path, stale.id)["status"] \
        == ConflictStatus.PENDING.value
    assert _conflict_row(db_path, fresh.id)["status"] \
        == ConflictStatus.PROCESSING.value
    assert _conflict_row(db_path, pend.id)["status"] \
        == ConflictStatus.PENDING.value


# ===========================================================================
# Part B — Phase 5 handler: LLM verify/fix
# ===========================================================================

def _storage_dir() -> str:
    """The REAL storage dir under the tmp wiki root (the autouse fixture has
    redirected get_prelude_root)."""
    return wiki_storage.get_storage_dir(OWNER, REPONAME, RTYPE, LANG, BRANCH)


def _ctx(storage_dir=None, *, repo_path=None, baseline=None):
    """Build the 8-tuple `_wiki_context` returns.

    (repo_type, owner, repo, language, branch, storage_dir, repo_path,
    baseline)
    """
    if storage_dir is None:
        storage_dir = _storage_dir()
    return (RTYPE, OWNER, REPONAME, LANG, BRANCH, storage_dir,
            repo_path, baseline)


def _write_page(storage_dir, page_id, content) -> str:
    """Create the page file where read_page reads (round-trips)."""
    path = wiki_storage._resolve_multi_page_path(storage_dir, page_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def _read_page(page_id):
    return wiki_storage.read_page(OWNER, REPONAME, RTYPE, LANG, page_id, BRANCH)


def _patch_ctx(monkeypatch, ctx):
    import api.jobs.conflict_reconcile as cr
    monkeypatch.setattr(cr, "_wiki_context", lambda repo_key: ctx)


async def _make_reconcile_job(store):
    return await store.create_job(
        job_type=JobType.CONFLICT_RECONCILE,
        repo_key=SENTINEL_CONFLICT_REPO_KEY,
        trigger=TriggerType.SCHEDULED, priority=Priority.NORMAL,
        provider=PROVIDER, params={},
    )


# Sanity: confirm the write/read round-trip the handler depends on.
async def test_page_roundtrip_via_resolve_and_read():
    sd = _storage_dir()
    _write_page(sd, "page-rt", "# Hello\n\nbody\n")
    assert _read_page("page-rt") == "# Hello\n\nbody\n"


ORIGINAL_MD = (
    "# Overview\n\n"
    "Intro paragraph with enough text to anchor the page so that a\n"
    "similar-length rewrite is not rejected by the shrink guard.\n\n"
    "## Body\n\n"
    "ORIGINAL body text that the LLM may decide to correct or leave alone.\n"
    "It is reasonably long so edits and rewrites behave predictably.\n"
)


# --- 1. fix / edits -------------------------------------------------------

async def test_fix_edits_applies_and_resolves_fixed(store, db_path, monkeypatch,
                                                    llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "body wrong", "mode": "edits",
        "edits": [{"op": "replace_section_body",
                   "heading_path": ["Body"], "new_body": "CORRECTED"}],
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert "CORRECTED" in _read_page("page-one")
    updated = await store.get_conflict(c.id)
    assert updated.status == ConflictStatus.RESOLVED_FIXED
    res = json.loads(updated.resolution)
    assert res["verdict"] == "fix"
    assert res["mode"] == "edits"
    # last_checked_page_hash recorded.
    assert _conflict_row(db_path, c.id)["last_checked_page_hash"] is not None


# --- 2. no_discrepancy ----------------------------------------------------

async def test_no_discrepancy_dismissed_already_correct_page_unchanged(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    llm_stub.set_response(json.dumps({
        "verdict": "no_discrepancy", "reason": "page agrees with source",
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert _read_page("page-one") == ORIGINAL_MD
    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.DISMISSED_ALREADY_CORRECT


# --- 3. source_unavailable / page_missing verdicts ------------------------

async def test_source_unavailable_dismissed_false_alarm(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    llm_stub.set_response(json.dumps({
        "verdict": "source_unavailable", "reason": "cannot read source",
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert _read_page("page-one") == ORIGINAL_MD
    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.DISMISSED_FALSE_ALARM


async def test_verdict_page_missing_dismissed_invalid(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    llm_stub.set_response(json.dumps({
        "verdict": "page_missing", "reason": "page content empty",
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.DISMISSED_INVALID


# --- 4. fix / edits with empty list -> treated as no_discrepancy ----------

async def test_fix_edits_empty_list_treated_as_already_correct(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "nothing to do", "mode": "edits",
        "edits": [],
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert _read_page("page-one") == ORIGINAL_MD
    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.DISMISSED_ALREADY_CORRECT


# --- 5. shrink guard on full_rewrite --------------------------------------

async def test_full_rewrite_shrink_rejected_page_unchanged(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    # Far shorter than the original (>50% shrink) -> guard rejects it.
    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "rewrite", "mode": "full_rewrite",
        "content": "tiny",
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert _read_page("page-one") == ORIGINAL_MD  # unchanged
    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.DISMISSED_ALREADY_CORRECT


async def test_full_rewrite_similar_length_replaces_page(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    # Similar length (well above the 50% shrink floor) and distinct content.
    new_content = (
        "# Overview\n\n"
        "Rewritten intro paragraph with comparable length so the shrink\n"
        "guard accepts it as a legitimate full rewrite of the page.\n\n"
        "## Body\n\n"
        "REWRITTEN body text replacing the original verbatim content with\n"
        "an equally substantial description of the same subject matter.\n"
    )
    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "rewrite", "mode": "full_rewrite",
        "content": new_content,
    }))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert _read_page("page-one") == new_content
    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.RESOLVED_FIXED


# --- 6. deterministic page-missing: LLM never called ----------------------

async def test_missing_page_dismissed_invalid_without_llm(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    # Point at a storage_dir that has NO page file at all.
    sd = _storage_dir()
    os.makedirs(sd, exist_ok=True)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-ghost")
    # Arm a response; it must NOT be consumed (deterministic dismissal).
    llm_stub.set_response(json.dumps({"verdict": "no_discrepancy",
                                      "reason": "unused"}))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    updated = await store.get_conflict(c.id)
    assert updated.status == ConflictStatus.DISMISSED_INVALID
    res = json.loads(updated.resolution)
    assert res["phase"] == "deterministic"
    # The LLM was never invoked for this conflict.
    assert llm_stub.calls == []


# --- 7. lease released on rate-limit --------------------------------------

async def test_rate_limit_reraises_and_releases_lease(
        store, db_path, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-one", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    c = await _make_pending(store, page="page-one")
    llm_stub.raise_on_call(RateLimitError(provider=PROVIDER))

    job = await _make_reconcile_job(store)
    with pytest.raises(RateLimitError):
        await cr.handle_conflict_reconcile(job, store)

    # Lease released, NOT stuck in 'processing'.
    row = _conflict_row(db_path, c.id)
    assert row["status"] == ConflictStatus.PENDING.value
    assert row["processing_job_id"] is None
    assert row["processing_started_at"] is None


# --- 8. per-conflict containment ------------------------------------------

async def test_per_conflict_error_does_not_fail_job(
        store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    sd = _storage_dir()
    _write_page(sd, "page-boom", ORIGINAL_MD)
    _write_page(sd, "page-ok", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    boom = await _make_pending(store, page="page-boom", claim="b", ref="rb")
    ok = await _make_pending(store, page="page-ok", claim="o", ref="ro")

    # First LLM call explodes (generic), second returns a valid verdict.
    calls = {"n": 0}
    good = json.dumps({"verdict": "no_discrepancy", "reason": "fine"})

    async def side_effect(provider, model, prompt, cwd=None, effort=None):
        llm_stub.calls.append({"prompt_len": len(prompt or "")})
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("verify blew up")
        return good

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", side_effect)

    job = await _make_reconcile_job(store)
    # Must not raise.
    await cr.handle_conflict_reconcile(job, store)

    # Exactly one (whichever was processed first) stayed pending; the other
    # was resolved. Order is determined by list_conflicts (updated_at/id DESC),
    # so assert on the outcome shape, not on which specific id failed.
    statuses = {
        (await store.get_conflict(boom.id)).status,
        (await store.get_conflict(ok.id)).status,
    }
    assert statuses == {ConflictStatus.PENDING,
                        ConflictStatus.DISMISSED_ALREADY_CORRECT}
    # Both conflicts were attempted at the LLM layer (the failing one too).
    assert len(llm_stub.calls) == 2


# --- 9. per-run cap -------------------------------------------------------

async def test_per_run_cap_limits_llm_checks(store, monkeypatch, llm_stub):
    import api.jobs.conflict_reconcile as cr

    monkeypatch.setattr(cr, "_MAX_PER_RUN", 1)

    sd = _storage_dir()
    for p in ("page-a", "page-b", "page-c"):
        _write_page(sd, p, ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))

    a = await _make_pending(store, page="page-a", claim="ca", ref="ra")
    b = await _make_pending(store, page="page-b", claim="cb", ref="rb")
    cc = await _make_pending(store, page="page-c", claim="cc", ref="rc")

    llm_stub.set_response(json.dumps({"verdict": "no_discrepancy",
                                      "reason": "fine"}))

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    statuses = [
        (await store.get_conflict(a.id)).status,
        (await store.get_conflict(b.id)).status,
        (await store.get_conflict(cc.id)).status,
    ]
    resolved = [s for s in statuses
                if s == ConflictStatus.DISMISSED_ALREADY_CORRECT]
    pending = [s for s in statuses if s == ConflictStatus.PENDING]
    assert len(resolved) == 1
    assert len(pending) == 2
    # Exactly one LLM call was made.
    assert len(llm_stub.calls) == 1


# --- 10. light integration: real git repo, baseline source in prompt ------

async def test_baseline_source_makes_it_into_prompt(
        store, monkeypatch, llm_stub, tmp_path):
    """Build a real git repo with a committed source file; point the ctx's
    repo_path/baseline at it; report a conflict citing that file. Assert the
    prompt sent to the LLM is non-empty and includes the cited source."""
    import api.jobs.conflict_reconcile as cr

    repo_dir = tmp_path / "src-repo"
    repo_dir.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo_dir), *args],
                       check=True, capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "Test")
    src = repo_dir / "Widget.java"
    src.write_text(
        "public class Widget {\n"
        "    public int answer() { return 42; }\n"
        "}\n",
        encoding="utf-8",
    )
    git("add", "Widget.java")
    git("commit", "-q", "-m", "add widget")
    baseline = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        check=True, capture_output=True, text=True).stdout.strip()

    sd = _storage_dir()
    _write_page(sd, "page-widget", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd, repo_path=str(repo_dir),
                                 baseline=baseline))

    c = await _make_pending(store, page="page-widget", claim="claims 7",
                            ref="Widget.java:2")

    # Capture the exact prompt the stub received.
    captured = {}

    async def capture(provider, model, prompt, cwd=None, effort=None):
        captured["prompt"] = prompt
        captured["cwd"] = cwd
        llm_stub.calls.append({"prompt_len": len(prompt or "")})
        return json.dumps({"verdict": "no_discrepancy", "reason": "ok"})

    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", capture)

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    assert llm_stub.calls and llm_stub.calls[0]["prompt_len"] > 0
    # The baseline source content reached the prompt.
    assert "answer" in captured["prompt"]
    assert "Widget.java" in captured["prompt"]
    # cwd is the repo path (agentic Read/Grep run there).
    assert captured["cwd"] == str(repo_dir)
    assert (await store.get_conflict(c.id)).status \
        == ConflictStatus.DISMISSED_ALREADY_CORRECT


async def test_deferred_analytics_carries_error_text(
        store, monkeypatch, llm_stub):
    """Observability fix (prod conflict #16, 2026-07-18): a verify failure
    must record CONFLICT_DEFERRED with a diagnosable error in detail — with
    only the 'verify_failed' tag, diagnosing the 3-day stall required a live
    repro because the real error existed solely in container logs.

    The diagnosability pole of the redaction contract (B3 round 2): a
    heading target whose text EXISTS in the page (here 'Intro paragraph' —
    body text, not a heading) is persisted verbatim, because it is already
    on-disk wiki content. Raised organically through the real apply_edits."""
    import api.jobs.conflict_reconcile as cr
    from api import analytics

    sd = _storage_dir()
    _write_page(sd, "page-boom", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))
    await _make_pending(store, page="page-boom", claim="b", ref="rb")

    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "wrong body", "mode": "edits",
        "edits": [{"op": "replace_section_body",
                   "heading_path": ["Intro paragraph"], "new_body": "x"}],
    }))

    recorded: list = []
    async def capture(**kw):
        recorded.append(kw)
    # conflict_reconcile does `from api import analytics` inside functions,
    # so patch the module object itself.
    monkeypatch.setattr(analytics, "record", capture)

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    deferred = [r for r in recorded
                if r.get("event_type") == analytics.E.CONFLICT_DEFERRED]
    assert deferred, f"no CONFLICT_DEFERRED among {[r.get('event_type') for r in recorded]}"
    detail = deferred[0].get("detail") or {}
    assert detail.get("reason") == "verify_failed"
    # In-page target text survives redaction — that is the diagnosability
    # that mattered for prod #16 (which heading the LLM aimed at).
    assert detail.get("error") == \
        "HeadingNotFound: heading_path=['Intro paragraph']"


async def test_deferred_analytics_redacts_heading_path_not_in_page(
        store, monkeypatch, llm_stub):
    """Adversarial pole (codex round-2 BLOCKING): a secret-shaped string
    riding in heading_path — NOT present anywhere in the page — must never
    reach analytics; it is replaced by a length placeholder. Raised
    organically through the real apply_edits/find_section path."""
    import api.jobs.conflict_reconcile as cr
    from api import analytics

    sd = _storage_dir()
    _write_page(sd, "page-hpath", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))
    await _make_pending(store, page="page-hpath", claim="b", ref="rb")

    smuggled = "NOT-A-REAL-credential-hunter2"
    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "malformed", "mode": "edits",
        "edits": [{"op": "replace_section_body",
                   "heading_path": [smuggled], "new_body": "x"}],
    }))

    recorded: list = []
    async def capture(**kw):
        recorded.append(kw)
    monkeypatch.setattr(analytics, "record", capture)

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    deferred = [r for r in recorded
                if r.get("event_type") == analytics.E.CONFLICT_DEFERRED]
    assert deferred
    detail = deferred[0].get("detail") or {}
    assert detail.get("error") == \
        f"HeadingNotFound: heading_path=['<not-in-page len={len(smuggled)}>']"
    assert smuggled not in json.dumps(detail)


async def test_deferred_analytics_redacts_non_structural_errors(
        store, monkeypatch, llm_stub):
    """codex CR-001: provider/CLI/generic failures may embed model output or
    credentials — analytics must carry the exception TYPE only."""
    import api.jobs.conflict_reconcile as cr
    from api import analytics

    sd = _storage_dir()
    _write_page(sd, "page-boom", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))
    await _make_pending(store, page="page-boom", claim="b", ref="rb")

    async def blow_up(provider, model, prompt, cwd=None, effort=None):
        raise RuntimeError("secret-laden CLI output: token=abc123")
    from api import wiki_llm
    monkeypatch.setattr(wiki_llm, "call_llm", blow_up)

    recorded: list = []
    async def capture(**kw):
        recorded.append(kw)
    monkeypatch.setattr(analytics, "record", capture)

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    deferred = [r for r in recorded
                if r.get("event_type") == analytics.E.CONFLICT_DEFERRED]
    assert deferred
    err = (deferred[0].get("detail") or {}).get("error")
    assert err == "RuntimeError"          # type only
    assert "token" not in (err or "")     # nothing leaked


async def test_deferred_analytics_redacts_invalid_edit_op(
        store, monkeypatch, llm_stub):
    """Adversarial (branch risk review B3): InvalidEditOp messages interpolate
    LLM-controlled op fields verbatim — a malformed response can smuggle
    arbitrary model output (here a secret-shaped string IN the op name, which
    the real `apply_edits` echoes into the message as `Unknown op=...`).
    Unlike the heading-path types it must NOT be allowlisted: analytics gets
    the type name only. Raised organically through the full verify path, not
    a hand-crafted raise."""
    import api.jobs.conflict_reconcile as cr
    from api import analytics

    sd = _storage_dir()
    _write_page(sd, "page-evil", ORIGINAL_MD)
    _patch_ctx(monkeypatch, _ctx(sd))
    await _make_pending(store, page="page-evil", claim="b", ref="rb")

    llm_stub.set_response(json.dumps({
        "verdict": "fix", "reason": "malformed", "mode": "edits",
        "edits": [{"op": "AKIA_FAKE_SECRET_TOKEN_1234",
                   "heading_path": ["Body"], "new_body": "x"}],
    }))

    recorded: list = []
    async def capture(**kw):
        recorded.append(kw)
    monkeypatch.setattr(analytics, "record", capture)

    job = await _make_reconcile_job(store)
    await cr.handle_conflict_reconcile(job, store)

    deferred = [r for r in recorded
                if r.get("event_type") == analytics.E.CONFLICT_DEFERRED]
    assert deferred
    err = (deferred[0].get("detail") or {}).get("error")
    assert err == "InvalidEditOp"                # type only, no message
    assert "AKIA_FAKE_SECRET" not in json.dumps(
        deferred[0].get("detail") or {})         # secret nowhere in detail


def test_safe_verify_error_contract_per_type():
    """Pin the full `_safe_verify_error` contract, one case per persisted
    exception shape (branch risk review B3 round 2 — every shape gets an
    explicit verdict, so a future subclass addition must consciously choose).

    Nothing LLM-controlled is persisted unless it already exists in the
    page: HeadingNotFound/HeadingAmbiguous render the STRUCTURED
    heading_path with per-element in-page redaction (never the message
    text); json.JSONDecodeError keeps its parser-generated message;
    InvalidEditOp, the EditError base, subclasses of allowlisted types, and
    everything else render the type name only."""
    from api.jobs.conflict_reconcile import _safe_verify_error
    from api.wiki_markdown import (
        EditError, HeadingAmbiguous, HeadingNotFound, InvalidEditOp,
    )

    page = "# Overview\n\n## `foo()`\n\nbody text\n"
    # Deliberately fake, secret-SHAPED marker (never a real credential).
    marker = "NOT-A-REAL-credential-hunter2"

    # In-page element kept verbatim; the prod-#16 shape (plain-text target
    # vs backticked heading) keeps its text — substring of the heading.
    e = HeadingNotFound("msg ignored", heading_path=["foo()"])
    assert _safe_verify_error(e, page_md=page) == \
        "HeadingNotFound: heading_path=['foo()']"
    # Not-in-page element → length placeholder; mixed path redacts per
    # element.
    e = HeadingAmbiguous("msg ignored", heading_path=["Overview", marker])
    assert _safe_verify_error(e, page_md=page) == (
        "HeadingAmbiguous: heading_path=['Overview', "
        f"'<not-in-page len={len(marker)}>']")
    # The interpolated MESSAGE is never trusted — a secret-laden message
    # with no structured path renders type-only.
    e = HeadingNotFound(f"No section matches heading_path=[{marker!r}]")
    assert _safe_verify_error(e, page_md=page) == "HeadingNotFound"
    # No page content available → type-only (nothing to prove safety
    # against).
    e = HeadingNotFound("msg", heading_path=["foo()"])
    assert _safe_verify_error(e, page_md=None) == "HeadingNotFound"

    # Exact-type allowlist: a SUBCLASS of an allowlisted type is not
    # trusted.
    class SneakyNotFound(HeadingNotFound):
        pass
    e = SneakyNotFound("msg", heading_path=[marker])
    assert _safe_verify_error(e, page_md=marker) == "SneakyNotFound"

    jde = json.JSONDecodeError("Expecting value", "not json", 0)
    assert _safe_verify_error(jde).startswith("JSONDecodeError: Expecting value")

    for exc in (InvalidEditOp(f"Unknown op={marker!r}"),
                EditError(marker),
                RuntimeError(marker),
                ValueError(marker)):
        rendered = _safe_verify_error(exc)
        assert rendered == type(exc).__name__
        assert marker not in rendered

    # Cap applies to the structured rendering too.
    long_el = "y" * 500
    e = HeadingNotFound("msg", heading_path=[long_el])
    assert len(_safe_verify_error(e, page_md=long_el)) == 300


def test_heading_ambiguous_organic_raise_carries_structured_path():
    """The REAL HeadingAmbiguous raise site must attach heading_path (codex
    round 3: only hand-built instances were tested, so the raise site could
    silently stop attaching it and analytics would degrade to type-only).
    Two same-named headings under different parents → organic ambiguity via
    the real apply_edits, then assert the structured rendering."""
    from api.jobs.conflict_reconcile import _safe_verify_error
    from api.wiki_markdown import HeadingAmbiguous, apply_edits

    page = (
        "# Alpha\n\n## Same\n\nbody a\n\n"
        "# Beta\n\n## Same\n\nbody b\n"
    )
    with pytest.raises(HeadingAmbiguous) as ei:
        apply_edits(page, [{"op": "replace_section_body",
                            "heading_path": ["Same"], "new_body": "x"}])
    assert ei.value.heading_path == ["Same"]
    assert _safe_verify_error(ei.value, page_md=page) == \
        "HeadingAmbiguous: heading_path=['Same']"

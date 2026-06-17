"""Tests for the wiki<->source conflict store.

Covers the pure helpers in `api.conflict_model` (fingerprint, status sets,
cap-exceeded exception) and the SQLite persistence on `api.job_store.JobStore`
(`report_conflict` upsert/dedup/caps, `list_conflicts`, `conflict_summary`,
`get_conflict`).

No HTTP, no LLM. Each test gets a tmp SQLite path via the `store` fixture.
Mirrors the style of `test_job_store.py`.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from api.conflict_model import (
    MAX_PENDING_GLOBAL,
    MAX_PENDING_PER_PAGE,
    MAX_PENDING_PER_REPO,
    OPEN_CONFLICT_STATUSES,
    TERMINAL_CONFLICT_STATUSES,
    ConflictCapExceeded,
    ConflictStatus,
    WikiConflict,
    conflict_fingerprint,
)
from api.job_model import make_repo_key
from api.job_store import JobStore


pytestmark = pytest.mark.api


REPO = make_repo_key("local", "alice", "myrepo", "en", branch="main")
REPO2 = make_repo_key("local", "bob", "another", "en", branch="main")
PAGE = "architecture/overview"


@pytest.fixture
def store(db_path):
    return JobStore(db_path=str(db_path))


# ---------------------------------------------------------------------------
# Direct-sqlite helpers — assert on rows/events the store wrote.
# ---------------------------------------------------------------------------

def _raw(db_path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _count_rows(db_path) -> int:
    conn = _raw(db_path)
    try:
        return conn.execute("SELECT COUNT(*) c FROM wiki_conflicts").fetchone()["c"]
    finally:
        conn.close()


def _count_events(db_path, conflict_id=None) -> int:
    conn = _raw(db_path)
    try:
        if conflict_id is None:
            return conn.execute(
                "SELECT COUNT(*) c FROM wiki_conflict_events"
            ).fetchone()["c"]
        return conn.execute(
            "SELECT COUNT(*) c FROM wiki_conflict_events WHERE conflict_id=?",
            (conflict_id,),
        ).fetchone()["c"]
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


def _set_status(db_path, conflict_id, status: ConflictStatus) -> None:
    """Force a terminal/open status via direct UPDATE (bypassing the store)."""
    conn = _raw(db_path)
    try:
        conn.execute(
            "UPDATE wiki_conflicts SET status=? WHERE id=?",
            (status.value, conflict_id),
        )
        conn.commit()
    finally:
        conn.close()


# ===========================================================================
# conflict_model — pure helpers (unit)
# ===========================================================================

@pytest.mark.unit
def test_fingerprint_is_sha256_truncated_to_32():
    fp = conflict_fingerprint(PAGE, "the claim", "Foo.java:10")
    assert len(fp) == 32
    assert all(c in "0123456789abcdef" for c in fp)


@pytest.mark.unit
def test_fingerprint_normalizes_whitespace_and_case():
    a = conflict_fingerprint(PAGE, "The   Claim Text", "Foo.java:10")
    b = conflict_fingerprint(PAGE, "the claim text", "foo.java:10")
    c = conflict_fingerprint(PAGE, "  the\tclaim\n text ", "FOO.JAVA:10")
    assert a == b == c


@pytest.mark.unit
def test_fingerprint_differs_on_claim_page_or_ref():
    base = conflict_fingerprint(PAGE, "claim", "ref")
    assert conflict_fingerprint(PAGE, "other claim", "ref") != base
    assert conflict_fingerprint("other/page", "claim", "ref") != base
    assert conflict_fingerprint(PAGE, "claim", "other ref") != base


@pytest.mark.unit
def test_fingerprint_none_source_ref_is_stable():
    # None and "" normalize to the same empty token.
    assert conflict_fingerprint(PAGE, "claim", None) == \
        conflict_fingerprint(PAGE, "claim", "")
    # None differs from a real ref.
    assert conflict_fingerprint(PAGE, "claim", None) != \
        conflict_fingerprint(PAGE, "claim", "ref")


@pytest.mark.unit
def test_status_sets_partition_cleanly():
    # Open and terminal are disjoint and together cover every status.
    assert OPEN_CONFLICT_STATUSES & TERMINAL_CONFLICT_STATUSES == frozenset()
    assert OPEN_CONFLICT_STATUSES | TERMINAL_CONFLICT_STATUSES == \
        frozenset(ConflictStatus)


@pytest.mark.unit
def test_cap_exceeded_carries_scope_and_limit():
    e = ConflictCapExceeded("per_repo", 200)
    assert e.scope == "per_repo"
    assert e.limit == 200
    assert "per_repo" in str(e)


# ===========================================================================
# report_conflict — new row
# ===========================================================================

async def test_report_new_conflict_is_pending(store):
    conflict, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="X extends Y",
        source_truth="X extends Z", source_ref="X.java:12",
        note="seen during read", page_hash="abc123",
    )
    assert was_new is True
    assert isinstance(conflict, WikiConflict)
    assert conflict.id > 0
    assert conflict.status == ConflictStatus.PENDING
    assert conflict.seen_count == 1
    assert conflict.repo_key == REPO
    assert conflict.page_id == PAGE
    assert conflict.wiki_claim == "X extends Y"
    assert conflict.source_truth == "X extends Z"
    assert conflict.source_ref == "X.java:12"
    assert conflict.note == "seen during read"
    assert conflict.page_hash_at_report == "abc123"
    assert conflict.created_at and conflict.updated_at
    assert conflict.first_seen_at and conflict.last_seen_at


async def test_report_derives_fingerprint_server_side(store):
    conflict, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="some claim",
        source_ref="Foo.java:1",
    )
    assert conflict.fingerprint == conflict_fingerprint(
        PAGE, "some claim", "Foo.java:1"
    )


async def test_report_optional_fields_default_none(store):
    conflict, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="bare claim",
    )
    assert conflict.source_truth is None
    assert conflict.source_ref is None
    assert conflict.note is None
    assert conflict.page_hash_at_report is None


# ===========================================================================
# report_conflict — dedup
# ===========================================================================

async def test_dedup_same_normalized_claim_and_ref(store):
    a, new_a = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="The   Claim",
        source_ref="Foo.java:10",
    )
    b, new_b = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="the claim",  # case+ws differ
        source_ref="foo.java:10",
    )
    assert new_a is True
    assert new_b is False
    assert b.id == a.id
    assert b.seen_count == 2
    # Only one row exists.
    assert len(await store.list_conflicts(repo_key=REPO)) == 1


async def test_dedup_increments_seen_count_each_repeat(store):
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    for expected in (2, 3, 4):
        conflict, was_new = await store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
        )
        assert was_new is False
        assert conflict.id == a.id
        assert conflict.seen_count == expected


async def test_different_source_ref_is_a_new_row(store):
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="Foo.java:1",
    )
    _, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="Foo.java:2",
    )
    assert was_new is True
    assert len(await store.list_conflicts(repo_key=REPO)) == 2


async def test_different_claim_is_a_new_row(store):
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim one", source_ref="ref",
    )
    _, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim two", source_ref="ref",
    )
    assert was_new is True
    assert len(await store.list_conflicts(repo_key=REPO)) == 2


async def test_dedup_refreshes_last_seen_at(store):
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    first_seen = a.first_seen_at
    b, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    # first_seen_at frozen, last_seen_at advanced (or at least not reverted).
    assert b.first_seen_at == first_seen
    assert b.last_seen_at >= a.last_seen_at


# ===========================================================================
# report_conflict — dedup never changes status
# ===========================================================================

@pytest.mark.parametrize("terminal", sorted(TERMINAL_CONFLICT_STATUSES,
                                            key=lambda s: s.value))
async def test_dedup_never_reopens_terminal_status(store, db_path, terminal):
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    _set_status(db_path, a.id, terminal)

    conflict, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    assert was_new is False
    assert conflict.id == a.id
    assert conflict.status == terminal          # still terminal, not reopened
    assert conflict.seen_count == 2             # but count still bumped


async def test_dedup_preserves_open_non_pending_status(store, db_path):
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    _set_status(db_path, a.id, ConflictStatus.PROCESSING)
    conflict, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    assert was_new is False
    assert conflict.status == ConflictStatus.PROCESSING
    assert conflict.seen_count == 2


# ===========================================================================
# Caps
# ===========================================================================

async def _fill_open(store, n, *, repo=REPO, page=PAGE):
    """Insert n distinct OPEN (pending) conflicts."""
    for i in range(n):
        await store.report_conflict(
            repo_key=repo, page_id=page, wiki_claim=f"claim {i}",
            source_ref=f"ref-{i}",
        )


async def test_per_page_cap_raises_with_scope(store, monkeypatch):
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_PAGE", 3)
    await _fill_open(store, 3)
    with pytest.raises(ConflictCapExceeded) as ei:
        await store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim="overflow", source_ref="r",
        )
    assert ei.value.scope == "per_page"
    assert ei.value.limit == 3


async def test_per_repo_cap_raises_with_scope(store, monkeypatch):
    # Per-repo trips before per-page: spread across pages so per-page never hits.
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_REPO", 3)
    for i in range(3):
        await store.report_conflict(
            repo_key=REPO, page_id=f"page/{i}", wiki_claim="claim",
            source_ref="ref",
        )
    with pytest.raises(ConflictCapExceeded) as ei:
        await store.report_conflict(
            repo_key=REPO, page_id="page/new", wiki_claim="claim",
            source_ref="ref",
        )
    assert ei.value.scope == "per_repo"
    assert ei.value.limit == 3


async def test_global_cap_raises_with_scope(store, monkeypatch):
    # Global trips before repo/page: spread across repos AND pages.
    monkeypatch.setattr("api.job_store.MAX_PENDING_GLOBAL", 3)
    for i in range(3):
        await store.report_conflict(
            repo_key=make_repo_key("local", "u", f"r{i}", "en", branch="main"),
            page_id=f"page/{i}", wiki_claim="claim", source_ref="ref",
        )
    with pytest.raises(ConflictCapExceeded) as ei:
        await store.report_conflict(
            repo_key=make_repo_key("local", "u", "rnew", "en", branch="main"),
            page_id="page/new", wiki_claim="claim", source_ref="ref",
        )
    assert ei.value.scope == "global"
    assert ei.value.limit == 3


async def test_dedup_at_cap_is_allowed(store, monkeypatch):
    """A repeat of an existing row is NOT a new row, so it must not be
    rejected even when the page is at its cap."""
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_PAGE", 3)
    await _fill_open(store, 3)
    # Re-report an existing fingerprint (claim 0) — dedup, no cap check.
    conflict, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim 0", source_ref="ref-0",
    )
    assert was_new is False
    assert conflict.seen_count == 2


async def test_terminal_rows_do_not_count_toward_cap(store, db_path, monkeypatch):
    """Caps count only OPEN statuses; terminal rows beyond the cap must not
    block new reports."""
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_PAGE", 3)
    # 5 rows, all driven terminal — far beyond the cap of 3.
    for i in range(5):
        c, _ = await store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim=f"old {i}",
            source_ref=f"old-{i}",
        )
        _set_status(db_path, c.id, ConflictStatus.RESOLVED_FIXED)

    # A genuinely new report must still succeed (0 open on this page).
    conflict, was_new = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="fresh", source_ref="fresh-ref",
    )
    assert was_new is True
    assert conflict.status == ConflictStatus.PENDING


async def test_cap_rejection_is_atomic(store, db_path, monkeypatch):
    """When a report is rejected by a cap, no partial row and no stray event
    are written."""
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_PAGE", 2)
    await _fill_open(store, 2)
    rows_before = _count_rows(db_path)
    events_before = _count_events(db_path)

    with pytest.raises(ConflictCapExceeded):
        await store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim="rejected", source_ref="x",
        )

    assert _count_rows(db_path) == rows_before
    assert _count_events(db_path) == events_before


# ===========================================================================
# Events
# ===========================================================================

async def test_new_report_writes_received_event(store, db_path):
    conflict, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    evs = _events(db_path, conflict.id)
    assert len(evs) == 1
    assert evs[0]["kind"] == "received"
    payload = json.loads(evs[0]["payload"])
    assert payload["page_id"] == PAGE


async def test_dedup_does_not_write_event(store, db_path):
    """A repeated report bumps the single row's seen_count but writes NO new
    event — otherwise reposting the same fingerprint would grow
    wiki_conflict_events unboundedly (review finding). Only the initial
    'received' event exists; the count lives on the row."""
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    for _ in range(3):
        a2, was_new = await store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
        )
        assert was_new is False
    evs = _events(db_path, a.id)
    assert [e["kind"] for e in evs] == ["received"]  # no 'deduped' events
    assert a2.seen_count == 4  # 1 new + 3 repeats, tracked on the row


# ===========================================================================
# list_conflicts
# ===========================================================================

async def test_list_filters_by_repo_key(store):
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="a", source_ref="r1",
    )
    await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="b", source_ref="r2",
    )
    out = await store.list_conflicts(repo_key=REPO)
    assert len(out) == 1
    assert out[0].repo_key == REPO


async def test_list_filters_by_status(store, db_path):
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="a", source_ref="r1",
    )
    b, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="b", source_ref="r2",
    )
    _set_status(db_path, b.id, ConflictStatus.RESOLVED_FIXED)

    pending = await store.list_conflicts(repo_key=REPO, status="pending")
    assert [c.id for c in pending] == [a.id]
    resolved = await store.list_conflicts(
        repo_key=REPO, status="resolved_fixed",
    )
    assert [c.id for c in resolved] == [b.id]


async def test_list_respects_limit(store):
    await _fill_open(store, 5)
    out = await store.list_conflicts(repo_key=REPO, limit=2)
    assert len(out) == 2


async def test_list_newest_first(store):
    ids = []
    for i in range(3):
        c, _ = await store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim=f"claim {i}",
            source_ref=f"ref-{i}",
        )
        ids.append(c.id)
    out = await store.list_conflicts(repo_key=REPO)
    # ORDER BY updated_at DESC, id DESC → most recently created first.
    assert [c.id for c in out] == list(reversed(ids))


async def test_list_no_repo_returns_all(store):
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="a", source_ref="r1",
    )
    await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="b", source_ref="r2",
    )
    out = await store.list_conflicts()
    assert len(out) == 2


# ===========================================================================
# conflict_summary
# ===========================================================================

async def test_summary_counts_per_status(store, db_path):
    # 2 pending, 1 resolved_fixed, 1 dismissed_invalid in REPO.
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="a", source_ref="r1",
    )
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="b", source_ref="r2",
    )
    c, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="c", source_ref="r3",
    )
    d, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="d", source_ref="r4",
    )
    _set_status(db_path, c.id, ConflictStatus.RESOLVED_FIXED)
    _set_status(db_path, d.id, ConflictStatus.DISMISSED_INVALID)

    summary = await store.conflict_summary(repo_key=REPO)
    assert summary.get("pending") == 2
    assert summary.get("resolved_fixed") == 1
    assert summary.get("dismissed_invalid") == 1


async def test_summary_repo_scoped_vs_global(store):
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="a", source_ref="r1",
    )
    await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="b", source_ref="r2",
    )
    await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="c", source_ref="r3",
    )
    scoped = await store.conflict_summary(repo_key=REPO2)
    assert scoped.get("pending") == 2
    overall = await store.conflict_summary()
    assert overall.get("pending") == 3


async def test_summary_empty_when_no_conflicts(store):
    assert await store.conflict_summary(repo_key=REPO) == {}


# ===========================================================================
# get_conflict
# ===========================================================================

async def test_get_conflict_found(store):
    a, _ = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    got = await store.get_conflict(a.id)
    assert got is not None
    assert got.id == a.id
    assert got.wiki_claim == "claim"


async def test_get_conflict_missing_returns_none(store):
    assert await store.get_conflict(999999) is None


# ===========================================================================
# Repo isolation
# ===========================================================================

async def test_same_fingerprint_different_repos_are_independent(store):
    a, new_a = await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    b, new_b = await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="claim", source_ref="ref",
    )
    # Same fingerprint, but different repo_key → two distinct rows.
    assert a.fingerprint == b.fingerprint
    assert new_a is True and new_b is True
    assert a.id != b.id
    assert a.seen_count == 1 and b.seen_count == 1


async def test_per_repo_cap_isolates_repos(store, monkeypatch):
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_REPO", 2)
    # Fill REPO to its repo cap across distinct pages.
    for i in range(2):
        await store.report_conflict(
            repo_key=REPO, page_id=f"p/{i}", wiki_claim="c", source_ref="r",
        )
    # REPO is full; REPO2 must still accept reports.
    conflict, was_new = await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="c", source_ref="r",
    )
    assert was_new is True
    assert conflict.repo_key == REPO2


async def test_list_and_summary_repo_isolation(store):
    await store.report_conflict(
        repo_key=REPO, page_id=PAGE, wiki_claim="a", source_ref="r1",
    )
    await store.report_conflict(
        repo_key=REPO2, page_id=PAGE, wiki_claim="b", source_ref="r2",
    )
    assert {c.repo_key for c in await store.list_conflicts(repo_key=REPO)} == {REPO}
    assert {c.repo_key for c in await store.list_conflicts(repo_key=REPO2)} == {REPO2}
    assert await store.conflict_summary(repo_key=REPO) == {"pending": 1}
    assert await store.conflict_summary(repo_key=REPO2) == {"pending": 1}


# ===========================================================================
# Concurrency — BEGIN IMMEDIATE must serialize the dedup upsert
# ===========================================================================

async def test_concurrent_same_fingerprint_one_row(store, db_path):
    n = 20
    results = await asyncio.gather(*[
        store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim="claim", source_ref="ref",
        )
        for _ in range(n)
    ])

    # Exactly one row exists.
    assert _count_rows(db_path) == 1

    # Exactly one report was the "new" one; the rest deduped.
    new_count = sum(1 for _conflict, was_new in results if was_new)
    assert new_count == 1

    # The final seen_count equals N (1 insert + N-1 dedup bumps).
    rows = await store.list_conflicts(repo_key=REPO)
    assert len(rows) == 1
    assert rows[0].seen_count == n


async def test_concurrent_distinct_fingerprints_all_insert(store, db_path):
    n = 15
    results = await asyncio.gather(*[
        store.report_conflict(
            repo_key=REPO, page_id=PAGE, wiki_claim=f"claim {i}",
            source_ref=f"ref-{i}",
        )
        for i in range(n)
    ])
    assert all(was_new for _conflict, was_new in results)
    assert _count_rows(db_path) == n
    ids = {c.id for c, _ in results}
    assert len(ids) == n

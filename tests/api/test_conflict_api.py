"""API-layer tests for the conflict-feedback intake + read endpoints.

Covers `POST /api/wiki/conflicts`, `GET /api/wiki/conflicts/summary`, and
`GET /api/wiki/conflicts/{key}` (see api/api.py and
docs/CONFLICT_FEEDBACK_DESIGN.md).

These tests isolate the HTTP/store behavior from `wiki_storage` on-disk
internals by monkeypatching the three storage lookups the endpoint uses on
`api.api._ws`:
  - `find_key_by_repo_branch(repo, branch)` — repo+branch -> [keys]
  - `branch_for_key(key)`                   — key -> human branch name
  - `read_page(...)`                        — page content or None

Real 5-part keys (`type__owner__repo__b-<hex>__lang`) are used throughout so
the genuine key-shape validation (`_try_split_5part` / `_parse_repo_key`)
still runs.
"""
from __future__ import annotations

import pytest

pytestmark = pytest.mark.api


# A real 5-part branch-aware key. `b-deadbeef` is exactly 8 hex chars, which
# satisfies `_BRANCH_ID_RE = ^b-[0-9a-f]{8,}$`.
KEY = "github__o__r__b-deadbeef__en"
KEY2 = "github__o__r2__b-cafebabe__en"
PAGE_ID = "overview"
PAGE_BODY = "# Overview\n\nThe service starts on port 8080.\n"


@pytest.fixture
def _ws_ok(monkeypatch):
    """Patch the storage layer so a single wiki + page exist.

    `find_key_by_repo_branch` resolves ('r', 'main') -> [KEY].
    `branch_for_key` always returns 'main' so `_parse_wiki_key_branch`
    succeeds. `read_page` returns markdown (page exists).
    """
    from api import api as api_mod

    monkeypatch.setattr(
        api_mod._ws, "find_key_by_repo_branch",
        lambda repo, branch, subfolder=None: [KEY] if (repo, branch) == ("r", "main") else [],
    )
    monkeypatch.setattr(api_mod._ws, "branch_for_key", lambda key: "main")
    monkeypatch.setattr(
        api_mod._ws, "read_page",
        lambda owner, repo, repo_type, language, page_id, branch, subfolder="": (
            PAGE_BODY if page_id == PAGE_ID else None
        ),
    )
    return api_mod


def _body(**over):
    base = {"key": KEY, "page_id": PAGE_ID, "wiki_claim": "claims port 8080"}
    base.update(over)
    return base


async def _store():
    from api.api import _get_store
    return _get_store()


# ---------------------------------------------------------------------------
# 1. POST happy path (key identity)
# ---------------------------------------------------------------------------

async def test_post_happy_path_with_key(client, _ws_ok):
    r = await client.post("/api/wiki/conflicts", json=_body())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["was_new"] is True
    assert data["status"] == "pending"
    assert data["key"] == KEY
    assert data["page_id"] == PAGE_ID
    assert data["seen_count"] == 1
    assert data["fingerprint"]
    assert isinstance(data["id"], int)

    # The row is actually persisted in the (tmp) store.
    store = await _store()
    rows = await store.list_conflicts(repo_key=KEY)
    assert len(rows) == 1
    assert rows[0].id == data["id"]
    assert rows[0].page_id == PAGE_ID
    assert rows[0].status.value == "pending"


# ---------------------------------------------------------------------------
# 2-5. Identity resolution via repo+branch
# ---------------------------------------------------------------------------

async def test_post_repo_branch_resolves_key(client, _ws_ok):
    body = {"repo": "r", "branch": "main",
            "page_id": PAGE_ID, "wiki_claim": "x"}
    r = await client.post("/api/wiki/conflicts", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["key"] == KEY


async def test_post_repo_branch_ambiguous_is_409(client, _ws_ok, monkeypatch):
    monkeypatch.setattr(
        _ws_ok._ws, "find_key_by_repo_branch",
        lambda repo, branch, subfolder=None: [KEY, KEY2],
    )
    body = {"repo": "r", "branch": "main",
            "page_id": PAGE_ID, "wiki_claim": "x"}
    r = await client.post("/api/wiki/conflicts", json=body)
    assert r.status_code == 409, r.text


async def test_post_repo_branch_forwards_subfolder(client, _ws_ok, monkeypatch):
    """The endpoint threads `subfolder` to find_key_by_repo_branch so a
    whole-repo and a subfolder wiki of the same repo+branch stay disjoint.

    Absent → None (match any, legacy); "" → whole-repo strict; "<x>" → that
    subfolder. Here two wikis share (r, main); only the subfolder value picks
    the subfolder key, and an unscoped report still 409s on the twin pair."""
    seen = {}

    def fake(repo, branch, subfolder=None):
        seen["subfolder"] = subfolder
        if subfolder == "svc":
            return [KEY2]            # the subfolder wiki ONLY
        if subfolder == "":
            return [KEY]             # the whole-repo wiki ONLY
        return [KEY, KEY2]           # None → both match → ambiguous

    monkeypatch.setattr(_ws_ok._ws, "find_key_by_repo_branch", fake)
    monkeypatch.setattr(_ws_ok._ws, "branch_for_key", lambda key: "main")
    monkeypatch.setattr(
        _ws_ok._ws, "read_page",
        lambda owner, repo, repo_type, language, page_id, branch, subfolder="": (
            PAGE_BODY if page_id == PAGE_ID else None
        ),
    )
    base = {"repo": "r", "branch": "main", "page_id": PAGE_ID, "wiki_claim": "x"}

    # subfolder="svc" → resolves the subfolder key, not 409.
    r = await client.post("/api/wiki/conflicts", json={**base, "subfolder": "svc"})
    assert r.status_code == 200, r.text
    assert r.json()["key"] == KEY2
    assert seen["subfolder"] == "svc"

    # subfolder="" → whole-repo key strictly.
    r = await client.post("/api/wiki/conflicts", json={**base, "subfolder": ""})
    assert r.status_code == 200, r.text
    assert r.json()["key"] == KEY
    assert seen["subfolder"] == ""

    # absent → None → both match → 409 (legacy/backward-compatible behaviour).
    r = await client.post("/api/wiki/conflicts", json=base)
    assert r.status_code == 409, r.text
    assert seen["subfolder"] is None


async def test_post_repo_branch_no_match_is_404(client, _ws_ok):
    body = {"repo": "nope", "branch": "main",
            "page_id": PAGE_ID, "wiki_claim": "x"}
    r = await client.post("/api/wiki/conflicts", json=body)
    assert r.status_code == 404, r.text


async def test_post_no_identity_is_400(client, _ws_ok):
    # Neither key nor repo+branch.
    body = {"page_id": PAGE_ID, "wiki_claim": "x"}
    r = await client.post("/api/wiki/conflicts", json=body)
    assert r.status_code == 400, r.text


async def test_post_repo_without_branch_is_400(client, _ws_ok):
    # `repo` alone is not a complete identity -> falls through to 400.
    body = {"repo": "r", "page_id": PAGE_ID, "wiki_claim": "x"}
    r = await client.post("/api/wiki/conflicts", json=body)
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# 6. Malformed / 4-part key -> 400
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_key", [
    "github__o__r__en",          # 4-part legacy (forbidden shape)
    "not-a-key",                 # single token
    "github__o__r__main__en",    # 5 segments but bad branch_id (not b-<hex>)
    "github__o__r__b-xyz__en",   # branch_id not hex
])
async def test_post_malformed_key_is_400(client, _ws_ok, bad_key):
    r = await client.post("/api/wiki/conflicts", json=_body(key=bad_key))
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# 7. Missing page -> 404
# ---------------------------------------------------------------------------

async def test_post_missing_page_is_404(client, _ws_ok):
    r = await client.post(
        "/api/wiki/conflicts",
        json=_body(page_id="does-not-exist"),
    )
    assert r.status_code == 404, r.text


# ---------------------------------------------------------------------------
# 8. Dedup
# ---------------------------------------------------------------------------

async def test_post_dedup_folds_into_one_row(client, _ws_ok):
    b = _body()
    r1 = await client.post("/api/wiki/conflicts", json=b)
    r2 = await client.post("/api/wiki/conflicts", json=b)
    assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
    d1, d2 = r1.json(), r2.json()
    assert d1["was_new"] is True and d1["seen_count"] == 1
    assert d2["was_new"] is False
    assert d2["seen_count"] == 2
    assert d2["id"] == d1["id"]
    assert d2["fingerprint"] == d1["fingerprint"]

    store = await _store()
    rows = await store.list_conflicts(repo_key=KEY)
    assert len(rows) == 1  # one logical conflict, not two


# ---------------------------------------------------------------------------
# 9. Cap exceeded -> 429
# ---------------------------------------------------------------------------

async def test_post_cap_exceeded_is_429(client, _ws_ok, monkeypatch):
    # Tiny per-page cap: enforce_caps counts OPEN rows BEFORE inserting a new
    # one, so a cap of 1 admits the first NEW row and rejects the second.
    monkeypatch.setattr("api.job_store.MAX_PENDING_PER_PAGE", 1)

    # First distinct conflict (distinct wiki_claim -> distinct fingerprint).
    r1 = await client.post(
        "/api/wiki/conflicts", json=_body(wiki_claim="first claim"))
    assert r1.status_code == 200, r1.text

    # Second distinct conflict on the same page now trips the cap.
    r2 = await client.post(
        "/api/wiki/conflicts", json=_body(wiki_claim="second claim"))
    assert r2.status_code == 429, r2.text


# ---------------------------------------------------------------------------
# 10. Oversized field -> 422 (Pydantic validation)
# ---------------------------------------------------------------------------

async def test_post_oversized_field_is_422(client, _ws_ok):
    from api.conflict_model import MAX_FIELD_LEN
    huge = "x" * (MAX_FIELD_LEN + 1)
    r = await client.post("/api/wiki/conflicts", json=_body(wiki_claim=huge))
    assert r.status_code == 422, r.text


# ---------------------------------------------------------------------------
# 11. Token gate
# ---------------------------------------------------------------------------

async def test_token_gate_missing_token_is_401(client, _ws_ok, monkeypatch):
    monkeypatch.setenv("PRELUDE_CONFLICT_TOKEN", "s3cret")
    r = await client.post("/api/wiki/conflicts", json=_body())
    assert r.status_code == 401, r.text


async def test_token_gate_correct_token_is_200(client, _ws_ok, monkeypatch):
    monkeypatch.setenv("PRELUDE_CONFLICT_TOKEN", "s3cret")
    r = await client.post(
        "/api/wiki/conflicts", json=_body(),
        headers={"X-Prelude-Conflict-Token": "s3cret"},
    )
    assert r.status_code == 200, r.text


async def test_token_gate_wrong_token_is_401(client, _ws_ok, monkeypatch):
    monkeypatch.setenv("PRELUDE_CONFLICT_TOKEN", "s3cret")
    r = await client.post(
        "/api/wiki/conflicts", json=_body(),
        headers={"X-Prelude-Conflict-Token": "wrong"},
    )
    assert r.status_code == 401, r.text


# ---------------------------------------------------------------------------
# 12. Intake disabled -> 503
# ---------------------------------------------------------------------------

async def test_intake_disabled_is_503(client, _ws_ok, monkeypatch):
    monkeypatch.setenv("PRELUDE_CONFLICT_INTAKE_DISABLED", "1")
    r = await client.post("/api/wiki/conflicts", json=_body())
    assert r.status_code == 503, r.text


# ---------------------------------------------------------------------------
# 13. GET list for a key
# ---------------------------------------------------------------------------

async def test_get_list_for_key(client, _ws_ok):
    # Seed two distinct conflicts on the page.
    await client.post("/api/wiki/conflicts", json=_body(wiki_claim="claim A"))
    await client.post("/api/wiki/conflicts", json=_body(wiki_claim="claim B"))

    r = await client.get(f"/api/wiki/conflicts/{KEY}")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["key"] == KEY
    assert data["count"] == 2
    assert len(data["conflicts"]) == 2
    claims = {c["wiki_claim"] for c in data["conflicts"]}
    assert claims == {"claim A", "claim B"}
    # Shape of a serialized conflict row.
    first = data["conflicts"][0]
    for field in ("id", "repo_key", "page_id", "status", "seen_count"):
        assert field in first


async def test_get_list_status_filter(client, _ws_ok):
    await client.post("/api/wiki/conflicts", json=_body(wiki_claim="claim A"))

    ok = await client.get(f"/api/wiki/conflicts/{KEY}?status=pending")
    assert ok.status_code == 200, ok.text
    assert ok.json()["count"] == 1

    none = await client.get(f"/api/wiki/conflicts/{KEY}?status=resolved_fixed")
    assert none.status_code == 200, none.text
    assert none.json()["count"] == 0


async def test_get_list_bad_key_is_400(client, _ws_ok):
    r = await client.get("/api/wiki/conflicts/github__o__r__en")  # 4-part
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# 14. GET summary
# ---------------------------------------------------------------------------

async def test_get_summary_global_and_scoped(client, _ws_ok):
    await client.post("/api/wiki/conflicts", json=_body(wiki_claim="claim A"))
    await client.post("/api/wiki/conflicts", json=_body(wiki_claim="claim B"))

    # Global (no key) — all pending.
    g = await client.get("/api/wiki/conflicts/summary")
    assert g.status_code == 200, g.text
    gjson = g.json()
    assert gjson["key"] is None
    assert gjson["counts"].get("pending") == 2

    # Scoped to KEY — same counts (only KEY has rows).
    s = await client.get(f"/api/wiki/conflicts/summary?key={KEY}")
    assert s.status_code == 200, s.text
    sjson = s.json()
    assert sjson["key"] == KEY
    assert sjson["counts"].get("pending") == 2

    # Scoped to a different key with no rows -> empty counts.
    s2 = await client.get(f"/api/wiki/conflicts/summary?key={KEY2}")
    assert s2.status_code == 200, s2.text
    assert s2.json()["counts"] == {}


async def test_get_summary_bad_key_is_400(client, _ws_ok):
    r = await client.get("/api/wiki/conflicts/summary?key=github__o__r__en")
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# Six-point P2: report-time FAQ handoff (+ the three race timings)
# ---------------------------------------------------------------------------

FAQ_PAGE = "prelude-faq__how-is-tax-computed"


@pytest.fixture
def _ws_faq(monkeypatch, _ws_ok):
    from api import api as api_mod
    monkeypatch.setattr(
        api_mod._ws, "read_page",
        lambda owner, repo, repo_type, language, page_id, branch, subfolder="": (
            PAGE_BODY if page_id in (PAGE_ID, FAQ_PAGE,
                                     "prelude-faq__index") else None
        ),
    )
    return api_mod


async def _faq_cluster():
    from api.faq_store import FAQStore
    from api.job_model import now_aware
    fs = FAQStore()
    cid = await fs.create_cluster(
        KEY, "How is tax computed?", question="How is tax computed?",
        event_id=None, run_id="seed", now_iso=now_aware().isoformat())
    return fs, cid


async def test_report_time_handoff_marks_cluster(client, _ws_faq):
    """Race timing 1 (pre-generation): a conflict on an FAQ page marks the
    cluster IMMEDIATELY at report time — no reconcile run needed."""
    import json as _json
    fs, cid = await _faq_cluster()
    r = await client.post("/api/wiki/conflicts", json=_body(
        page_id=FAQ_PAGE, wiki_claim="the tax rate is hardcoded"))
    assert r.status_code == 200
    conflict_id = r.json()["id"]
    row = await fs.get_cluster(cid)
    assert "conflict" in _json.loads(row["regen_reasons"])
    assert conflict_id in _json.loads(row["pending_conflict_ids"])


async def test_duplicate_report_is_idempotent_but_retries_marking(
        client, _ws_faq):
    """Race timing 3 (duplicate report): the same fingerprint reported twice
    marks the cluster exactly once; a duplicate AFTER a wiped marking (prior
    FAQ-side failure) re-marks it (codex: duplicates must retry)."""
    import json as _json
    fs, cid = await _faq_cluster()
    body = _body(page_id=FAQ_PAGE, wiki_claim="dup claim")
    r1 = await client.post("/api/wiki/conflicts", json=body)
    r2 = await client.post("/api/wiki/conflicts", json=body)
    assert r1.json()["was_new"] is True and r2.json()["was_new"] is False
    row = await fs.get_cluster(cid)
    ids = _json.loads(row["pending_conflict_ids"])
    assert ids.count(r1.json()["id"]) == 1          # marked exactly once
    # Simulate a prior marking failure: wipe, then duplicate-report again.
    import sqlite3
    conn = sqlite3.connect(fs._db_path)
    conn.execute("UPDATE clusters SET pending_conflict_ids='[]',"
                 " regen_reasons='[]' WHERE id=?", (cid,))
    conn.commit(); conn.close()
    r3 = await client.post("/api/wiki/conflicts", json=body)
    assert r3.json()["was_new"] is False
    row = await fs.get_cluster(cid)
    assert r1.json()["id"] in _json.loads(row["pending_conflict_ids"])


async def test_mid_generation_conflict_survives_publication(client, _ws_faq):
    """Race timing 2 (arrived during generation): a conflict reported AFTER
    the generation snapshot must survive publication's compare-and-clear
    (HR #2 semantics, now reachable via the report-time path)."""
    import json as _json
    fs, cid = await _faq_cluster()
    snapshot_reasons = []                       # generation started here
    r = await client.post("/api/wiki/conflicts", json=_body(
        page_id=FAQ_PAGE, wiki_claim="arrived mid-generation"))
    assert r.status_code == 200
    mid_id = r.json()["id"]
    # Publication clears only the snapshot; the newcomer must survive.
    from api.faq_store import FaqConfig
    from api.job_model import now_aware
    await fs.commit_publication(
        cid, route=2, victim_id=None, page_content_hash="h" * 64,
        wiki_commit="c" * 40, cited_files=["src/a.py"], variants_count=1,
        answer_source="source", cleared_reasons=snapshot_reasons,
        cleared_conflict_ids=[], cfg=FaqConfig(), now=now_aware())
    row = await fs.get_cluster(cid)
    assert "conflict" in _json.loads(row["regen_reasons"])
    assert mid_id in _json.loads(row["pending_conflict_ids"])


async def test_faq_index_conflict_sets_rerender(client, _ws_faq):
    from api.faq_store import FAQStore
    fs = FAQStore()
    r = await client.post("/api/wiki/conflicts", json=_body(
        page_id="prelude-faq__index", wiki_claim="index lists a dead page"))
    assert r.status_code == 200
    import sqlite3
    conn = sqlite3.connect(fs._db_path)
    got = conn.execute("SELECT rerender_needed FROM repo_state WHERE"
                       " repo_key=?", (KEY,)).fetchone()
    conn.close()
    assert got and got[0] == 1

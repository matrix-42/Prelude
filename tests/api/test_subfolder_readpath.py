"""P4 — READ-side subfolder threading (docs/SUBFOLDER_WIKI_DESIGN.md §8b;
test plan G-PATHS / G-REGRESSION).

P4 threads `subfolder` (default "") through the READ/SETTINGS endpoints so a
subfolder-scoped wiki and the whole-repo wiki of the SAME repo+branch are
distinct, coexisting entries. The INVARIANT under test: an omitted/empty
subfolder is BYTE-IDENTICAL to today — it resolves the plain branch dir, query
params default "", model fields default None/"".

Covered here:
- cache round-trip: POST /api/wiki_cache whole-repo vs subfolder="fortincm"
  (same owner/repo/branch, DIFFERENT content) → each GET returns its own; the
  whole-repo GET (no subfolder param) does NOT return the subfolder wiki.
- DELETE scoped is isolated: deleting subfolder="fortincm" leaves whole-repo.
- status scoped: a job whose params carry subfolder="fortincm" reads the scoped
  manifest/pages.
- /api/branch/canonical returns the SCOPED key (and != whole-repo key).
- /api/processed_projects carries subfolder + correct attribution (proves the
  get_storage_dir_by_key fix resolves the scoped dir).
- NO-OP: GET/POST/DELETE with no subfolder resolves the pre-feature whole-repo
  dir; unsafe subfolder ("../x") → 400 on GET/DELETE/canonical.

Seeding mirrors tests/api/test_wiki_cache_branch.py + test_phase4_codex_fixes.py
(wiki_storage.get_storage_dir + update_generation_yaml_safe). Uses the `client`
fixture from tests/api/conftest.py (autouse `_isolate_env` redirects the wiki
storage root into tmp).
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from api import wiki_storage
from api.job_model import make_repo_key


pytestmark = pytest.mark.api


OWNER = "acme"
REPO = "acme"
REPO_TYPE = "github"
LANG = "en"
BRANCH = "main"
SUB = "fortincm"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _storage_dir(subfolder: str = "") -> Path:
    return Path(wiki_storage.get_storage_dir(
        OWNER, REPO, REPO_TYPE, LANG, BRANCH, subfolder))


def _seed_wiki(storage_dir: Path, page_body: str, *, subfolder: str = "",
               page_title: str = "Intro") -> None:
    """Write the smallest valid multi-module wiki at `storage_dir` (single
    synthetic-root module named after the repo, one page). Records
    init.subfolder when scoped so processed_projects can surface it and
    branch_for_key/subfolder_for_key can recover it."""
    storage_dir.mkdir(parents=True, exist_ok=True)
    init = {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
            "language": LANG, "branch": BRANCH}
    if subfolder:
        init["subfolder"] = subfolder
    with (storage_dir / "generation.yaml").open("w", encoding="utf-8") as f:
        yaml.safe_dump({"init": init}, f)
    mod_dir = storage_dir / "modules" / REPO
    (mod_dir / "pages").mkdir(parents=True, exist_ok=True)
    manifest = {
        "wiki_structure": {
            "id": REPO, "title": REPO,
            "pages": [{"id": "intro", "title": page_title, "filePaths": [],
                       "importance": "high", "relatedPages": []}],
        },
    }
    with (mod_dir / "manifest.json").open("w", encoding="utf-8") as f:
        json.dump(manifest, f)
    with (mod_dir / "pages" / "intro.md").open("w", encoding="utf-8") as f:
        f.write(f"# {page_title}\n\n{page_body}\n")


def _cache_body(page_content: str, *, subfolder: str | None = None) -> dict:
    """A WikiCacheRequest body for POST /api/wiki_cache."""
    body: dict = {
        "repo": {"owner": OWNER, "repo": REPO, "type": REPO_TYPE},
        "language": LANG,
        "branch": BRANCH,
        "provider": "claude-code-subscription",
        "model": "claude",
        "wiki_structure": {
            "id": REPO, "title": REPO, "description": REPO,
            "pages": [{"id": "intro", "title": "Intro", "content": page_content,
                       "filePaths": [], "importance": "high",
                       "relatedPages": []}],
        },
        "generated_pages": {
            "intro": {"id": "intro", "title": "Intro", "content": page_content,
                      "filePaths": [], "importance": "high", "relatedPages": []},
        },
    }
    if subfolder is not None:
        body["subfolder"] = subfolder
    return body


# ---------------------------------------------------------------------------
# Cache round-trip: whole-repo vs subfolder are distinct
# ---------------------------------------------------------------------------

async def test_cache_round_trip_whole_repo_and_subfolder_distinct(client):
    """POST whole-repo and subfolder="fortincm" (same repo+branch) with DIFFERENT
    page content; each GET returns its own; the two are distinct; and the
    whole-repo GET does NOT return the subfolder wiki."""
    # POST whole-repo (no subfolder key → byte-identical to a pre-feature write).
    rw = await client.post("/api/wiki_cache",
                           json=_cache_body("WHOLE-REPO-MARKER"))
    assert rw.status_code == 200, rw.text
    # POST subfolder.
    rs = await client.post("/api/wiki_cache",
                           json=_cache_body("SUBFOLDER-MARKER", subfolder=SUB))
    assert rs.status_code == 200, rs.text

    # GET each back with the matching subfolder.
    gw = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH})  # no subfolder → whole repo
    gs = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": SUB})
    assert gw.status_code == 200 and gs.status_code == 200, (gw.text, gs.text)
    wb, sb = gw.json(), gs.json()
    assert wb is not None and sb is not None

    w_content = wb["generated_pages"][f"{REPO}__intro"]["content"]
    s_content = sb["generated_pages"][f"{REPO}__intro"]["content"]
    # Each returns its own content; the whole-repo GET does NOT leak the
    # subfolder wiki and vice-versa.
    assert "WHOLE-REPO-MARKER" in w_content
    assert "SUBFOLDER-MARKER" not in w_content
    assert "SUBFOLDER-MARKER" in s_content
    assert "WHOLE-REPO-MARKER" not in s_content

    # And the two storage dirs are physically distinct.
    assert _storage_dir("") != _storage_dir(SUB)


async def test_cache_post_whole_repo_writes_no_subfolder_init(client):
    """A whole-repo POST (no subfolder) does NOT add init.subfolder — byte-
    identical to a pre-feature write."""
    r = await client.post("/api/wiki_cache", json=_cache_body("X"))
    assert r.status_code == 200, r.text
    gen = yaml.safe_load((_storage_dir("") / "generation.yaml").read_text())
    assert "subfolder" not in (gen.get("init") or {}), gen


async def test_cache_post_subfolder_records_init_subfolder(client):
    """A subfolder POST records init.subfolder so the scope is recoverable
    (subfolder_for_key / processed_projects), and the write lands in the scoped
    dir (resolved via get_storage_dir, which normalizes the subfolder)."""
    r = await client.post("/api/wiki_cache",
                          json=_cache_body("Y", subfolder=SUB))
    assert r.status_code == 200, r.text
    gen = yaml.safe_load((_storage_dir(SUB) / "generation.yaml").read_text())
    assert (gen.get("init") or {}).get("subfolder") == SUB
    # subfolder_for_key recovers the same value from the scoped key.
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    assert wiki_storage.subfolder_for_key(sub_key) == SUB


# ---------------------------------------------------------------------------
# DELETE scoped is isolated
# ---------------------------------------------------------------------------

async def test_delete_scoped_leaves_whole_repo(client):
    """Seed a whole-repo AND a scoped wiki; DELETE subfolder="fortincm" →
    the scoped wiki is gone, the whole-repo wiki SURVIVES."""
    _seed_wiki(_storage_dir(""), "WHOLE-REPO-MARKER")
    _seed_wiki(_storage_dir(SUB), "SUBFOLDER-MARKER", subfolder=SUB)
    assert _storage_dir("").is_dir() and _storage_dir(SUB).is_dir()

    d = await client.request("DELETE", "/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": SUB})
    assert d.status_code == 200, d.text

    # Scoped dir gone; whole-repo dir intact.
    assert not _storage_dir(SUB).exists()
    assert _storage_dir("").is_dir()
    # And the whole-repo wiki is still served.
    g = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH})
    assert g.status_code == 200 and g.json() is not None, g.text
    assert "WHOLE-REPO-MARKER" in \
        g.json()["generated_pages"][f"{REPO}__intro"]["content"]


async def test_delete_scoped_removes_only_its_schedule(client, app, db_path):
    """Deleting a scoped wiki removes ITS STALE_UPDATE schedule, not the
    whole-repo one (the schedule-cleanup key folds in the subfolder)."""
    from api.job_model import JobType
    from api.job_store import JobStore
    _seed_wiki(_storage_dir(""), "WR")
    _seed_wiki(_storage_dir(SUB), "SUB", subfolder=SUB)

    root_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    store = JobStore(db_path=str(db_path))
    app.state.store = store  # the endpoint resolves this exact instance
    await store.upsert_schedule(
        job_type=JobType.STALE_UPDATE, repo_key=root_key, cron="0 0 * * *")
    await store.upsert_schedule(
        job_type=JobType.STALE_UPDATE, repo_key=sub_key, cron="0 0 * * *")

    d = await client.request("DELETE", "/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": SUB})
    assert d.status_code == 200, d.text

    remaining = {s.repo_key for s in await store.list_schedules()
                 if s.job_type == JobType.STALE_UPDATE}
    assert sub_key not in remaining, "scoped schedule should be deleted"
    assert root_key in remaining, "whole-repo schedule must survive"


# ---------------------------------------------------------------------------
# status scoped
# ---------------------------------------------------------------------------

async def test_status_reads_scoped_manifest_and_pages(client, app, db_path):
    """A job whose params carry subfolder="fortincm" → status reads the SCOPED
    manifest/pages (the scoped page surfaces)."""
    from api.job_model import JobType, Priority, TriggerType
    from api.job_store import JobStore

    # Seed only the SCOPED wiki on disk (whole-repo dir intentionally absent so
    # a wrong resolution would surface no pages).
    _seed_wiki(_storage_dir(SUB), "SCOPED-PAGE-CONTENT", subfolder=SUB)

    store = JobStore(db_path=str(db_path))
    app.state.store = store
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    params = {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
              "language": LANG, "branch": BRANCH, "subfolder": SUB}
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=sub_key,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=params,
    )

    resp = await client.get(f"/api/wiki/status/{job.job_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # The scoped page (namespaced "<repo>__intro") surfaces from the scoped dir.
    pages = body["completed_pages"]
    assert f"{REPO}__intro" in pages, body
    assert "SCOPED-PAGE-CONTENT" in pages[f"{REPO}__intro"]["content"]


async def test_status_branch_present_subfolder_recovered_from_key(client, app, db_path):
    """A 5-part job whose params carry the branch but NOT the subfolder still
    reads the scoped dir: the subfolder recovery runs independently of branch
    recovery (gated on the key's scope segment != branch_id), so a scoped status
    never mis-reads the whole-repo dir."""
    from api.job_model import JobType, Priority, TriggerType
    from api.job_store import JobStore

    _seed_wiki(_storage_dir(SUB), "PRESENT-BRANCH-SCOPED", subfolder=SUB)
    # Whole-repo dir absent: a wrong (whole-repo) resolution would surface nothing.
    store = JobStore(db_path=str(db_path))
    app.state.store = store
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    # params carry branch but NOT subfolder → subfolder recovered from the key.
    params = {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
              "language": LANG, "branch": BRANCH}
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=sub_key,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=params,
    )
    resp = await client.get(f"/api/wiki/status/{job.job_id}")
    assert resp.status_code == 200, resp.text
    pages = resp.json()["completed_pages"]
    assert f"{REPO}__intro" in pages, resp.json()
    assert "PRESENT-BRANCH-SCOPED" in pages[f"{REPO}__intro"]["content"]


async def test_status_subfolder_recovered_from_generation_yaml(client, app, db_path):
    """Defense-in-depth: a 5-part job whose params lack BOTH branch and subfolder
    recovers them from the key's generation.yaml (branch_for_key recovers the
    branch; the gated subfolder block then recovers the scope) so its status
    still reads the scoped dir, not the whole-repo one."""
    from api.job_model import JobType, Priority, TriggerType
    from api.job_store import JobStore

    # Seed the scoped wiki; its generation.yaml carries init.branch + the scope.
    _seed_wiki(_storage_dir(SUB), "RECOVERED-SCOPED-CONTENT", subfolder=SUB)
    # Whole-repo dir absent: if recovery failed, no page would surface.
    store = JobStore(db_path=str(db_path))
    app.state.store = store
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    # params carry neither branch nor subfolder → both recovered from disk.
    params = {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
              "language": LANG}
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=sub_key,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription", params=params,
    )
    resp = await client.get(f"/api/wiki/status/{job.job_id}")
    assert resp.status_code == 200, resp.text
    pages = resp.json()["completed_pages"]
    assert f"{REPO}__intro" in pages, resp.json()
    assert "RECOVERED-SCOPED-CONTENT" in pages[f"{REPO}__intro"]["content"]


# ---------------------------------------------------------------------------
# /api/branch/canonical scoped key
# ---------------------------------------------------------------------------

async def test_branch_canonical_returns_scoped_key(client, tmp_path):
    """POST /api/branch/canonical with subfolder="fortincm" → repo_key folds the
    subfolder in (== make_repo_key(...,"fortincm")) and != the whole-repo key.
    Explicit branch + local_path avoids any real git (mirrors
    test_e_branch_canonical_returns_matching_5part_key)."""
    body = {
        "repo_type": REPO_TYPE, "owner": OWNER, "repo": REPO, "language": LANG,
        "branch": BRANCH, "local_path": str(tmp_path), "subfolder": SUB,
    }
    resp = await client.post("/api/branch/canonical", json=body)
    assert resp.status_code == 200, resp.text
    j = resp.json()
    assert j["branch"] == BRANCH
    assert j["repo_key"] == make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    assert j["repo_key"] != make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)


async def test_branch_canonical_no_subfolder_is_whole_repo_key(client, tmp_path):
    """No-op: omitting subfolder returns the plain whole-repo key (byte-identical
    to the pre-feature response)."""
    body = {"repo_type": REPO_TYPE, "owner": OWNER, "repo": REPO,
            "language": LANG, "branch": BRANCH, "local_path": str(tmp_path)}
    resp = await client.post("/api/branch/canonical", json=body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["repo_key"] == \
        make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)


# ---------------------------------------------------------------------------
# /api/processed_projects carries subfolder + correct attribution
# ---------------------------------------------------------------------------

async def test_processed_projects_carries_subfolder_and_attribution(client):
    """Seed a scoped wiki (generation.yaml init.subfolder + a manifest); the
    /api/processed_projects entry for that key has subfolder=="fortincm" and the
    right branch — proving get_storage_dir_by_key resolves the SCOPED dir (the
    bug fix: the old code rebuilt the dir from parts and dropped the subfolder)."""
    # Seed BOTH so the list has two entries for the same repo+branch.
    _seed_wiki(_storage_dir(""), "WR")
    _seed_wiki(_storage_dir(SUB), "SUB", subfolder=SUB)

    resp = await client.get("/api/processed_projects")
    assert resp.status_code == 200, resp.text
    entries = resp.json()

    root_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    by_id = {e["id"]: e for e in entries}
    assert root_key in by_id and sub_key in by_id, list(by_id)

    # Whole-repo entry: subfolder is "" / None.
    assert not by_id[root_key].get("subfolder")
    assert by_id[root_key]["branch"] == BRANCH
    # Scoped entry: subfolder == "fortincm", correct branch + title.
    assert by_id[sub_key]["subfolder"] == SUB
    assert by_id[sub_key]["branch"] == BRANCH
    # Title comes from the scoped dir's generation.yaml (capitalized repo name).
    assert by_id[sub_key]["title"] == REPO[:1].upper() + REPO[1:]


# ---------------------------------------------------------------------------
# NO-OP / byte-identical + unsafe-subfolder rejection
# ---------------------------------------------------------------------------

def test_no_subfolder_resolves_pre_feature_dir():
    """The whole-repo storage dir for an omitted subfolder is byte-identical to
    a no-subfolder-arg call (the pre-feature path)."""
    pre_feature = Path(wiki_storage.get_storage_dir(
        OWNER, REPO, REPO_TYPE, LANG, BRANCH))
    assert _storage_dir("") == pre_feature
    # And the "" alias really equals the branch-only key dir.
    assert pre_feature.name == make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)


async def test_get_wiki_cache_unsafe_subfolder_400(client):
    resp = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": "../escape"})
    assert resp.status_code == 400, resp.text
    assert ".." in resp.text or "subfolder" in resp.text.lower()


async def test_delete_wiki_cache_unsafe_subfolder_400(client):
    resp = await client.request("DELETE", "/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": "../escape"})
    assert resp.status_code == 400, resp.text
    assert ".." in resp.text or "subfolder" in resp.text.lower()


async def test_branch_canonical_unsafe_subfolder_400(client, tmp_path):
    resp = await client.post("/api/branch/canonical", json={
        "repo_type": REPO_TYPE, "owner": OWNER, "repo": REPO, "language": LANG,
        "branch": BRANCH, "local_path": str(tmp_path), "subfolder": "../escape"})
    assert resp.status_code == 400, resp.text
    assert ".." in resp.text or "subfolder" in resp.text.lower()


# ---------------------------------------------------------------------------
# Whole-repo DELETE is isolated from scoped siblings (the reverse direction)
# ---------------------------------------------------------------------------

async def test_delete_whole_repo_leaves_scoped(client):
    """Deleting the WHOLE-REPO wiki (no subfolder param) must NOT touch a scoped
    sibling — the reverse of test_delete_scoped_leaves_whole_repo."""
    _seed_wiki(_storage_dir(""), "WHOLE-REPO-MARKER")
    _seed_wiki(_storage_dir(SUB), "SUBFOLDER-MARKER", subfolder=SUB)

    d = await client.request("DELETE", "/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH})  # no subfolder → whole repo
    assert d.status_code == 200, d.text

    assert not _storage_dir("").exists()
    assert _storage_dir(SUB).is_dir()
    # The scoped wiki is still served.
    g = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": SUB})
    assert g.status_code == 200 and g.json() is not None, g.text
    assert "SUBFOLDER-MARKER" in \
        g.json()["generated_pages"][f"{REPO}__intro"]["content"]


# ---------------------------------------------------------------------------
# Filters: scoped vs whole-repo land in distinct dirs; whole-repo is no-op
# ---------------------------------------------------------------------------

async def test_filters_scoped_isolation_and_noop(client, tmp_path):
    """POST /api/wiki/filters for whole-repo and for subfolder="fortincm" (same
    repo+branch) → each set of filters lands in its OWN dir (load_file_filters
    reads them back distinctly); the whole-repo filters dir is the pre-feature
    one (no-op). Explicit branch + local_path avoids real git."""
    base = {"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
            "language": LANG, "branch": BRANCH, "local_path": str(tmp_path)}
    rw = await client.post("/api/wiki/filters",
                           json={**base, "excluded_dirs": "wholerepo_excl"})
    rs = await client.post("/api/wiki/filters",
                           json={**base, "subfolder": SUB,
                                 "excluded_dirs": "scoped_excl"})
    assert rw.status_code == 200 and rs.status_code == 200, (rw.text, rs.text)

    whole = wiki_storage.load_file_filters(OWNER, REPO, REPO_TYPE, LANG, BRANCH)
    scoped = wiki_storage.load_file_filters(OWNER, REPO, REPO_TYPE, LANG, BRANCH, SUB)
    assert whole["excluded_dirs"] == "wholerepo_excl"
    assert scoped["excluded_dirs"] == "scoped_excl"
    # No cross-contamination.
    assert whole["excluded_dirs"] != scoped["excluded_dirs"]


async def test_filters_whole_repo_unsafe_subfolder_400(client, tmp_path):
    resp = await client.post("/api/wiki/filters", json={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE, "language": LANG,
        "branch": BRANCH, "local_path": str(tmp_path), "subfolder": "../escape"})
    assert resp.status_code == 400, resp.text


# ---------------------------------------------------------------------------
# Cache POST: whole-repo aliases normalize; unsafe → 400 (not 500)
# ---------------------------------------------------------------------------

async def test_cache_post_dot_alias_is_whole_repo(client):
    """POST with subfolder="." (a whole-repo ALIAS) writes the whole-repo dir and
    does NOT record a literal init.subfolder="." (which would misclassify the
    project listing). It must NOT create a separate "." scope."""
    r = await client.post("/api/wiki_cache",
                          json=_cache_body("DOT-ALIAS", subfolder="."))
    assert r.status_code == 200, r.text
    # Wrote the whole-repo dir; no scoped init recorded.
    gen = yaml.safe_load((_storage_dir("") / "generation.yaml").read_text())
    assert "subfolder" not in (gen.get("init") or {}), gen
    # The whole-repo GET returns it.
    g = await client.get("/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH})
    assert g.status_code == 200 and g.json() is not None
    assert "DOT-ALIAS" in g.json()["generated_pages"][f"{REPO}__intro"]["content"]


async def test_cache_post_unsafe_subfolder_400(client):
    """POST with an unsafe subfolder → 400 (not a 500 from save_wiki_cache's
    broad except)."""
    r = await client.post("/api/wiki_cache",
                          json=_cache_body("X", subfolder="../escape"))
    assert r.status_code == 400, r.text


# ---------------------------------------------------------------------------
# Audit no-op: whole-repo delete records NO subfolder; scoped delete records it
# ---------------------------------------------------------------------------

async def test_delete_audit_detail_subfolder_conditional(client, app, db_path):
    """A whole-repo DELETE audit row carries NO 'subfolder' key (byte-identical
    to pre-feature); a scoped DELETE records subfolder="fortincm"."""
    from api.job_store import JobStore
    store = JobStore(db_path=str(db_path))
    app.state.store = store

    # Whole-repo delete.
    _seed_wiki(_storage_dir(""), "WR")
    dw = await client.request("DELETE", "/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH})
    assert dw.status_code == 200, dw.text
    # Scoped delete.
    _seed_wiki(_storage_dir(SUB), "SUB", subfolder=SUB)
    ds = await client.request("DELETE", "/api/wiki_cache", params={
        "owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
        "language": LANG, "branch": BRANCH, "subfolder": SUB})
    assert ds.status_code == 200, ds.text

    rows = await store.list_audit(action="wiki_cache.delete")
    root_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    by_key = {r["repo_key"]: r for r in rows}
    assert "subfolder" not in by_key[root_key]["detail"], by_key[root_key]
    assert by_key[sub_key]["detail"].get("subfolder") == SUB, by_key[sub_key]


# ---------------------------------------------------------------------------
# status: whole-repo skips the disk read; corrupt/unsafe metadata is rejected
# ---------------------------------------------------------------------------

async def test_status_whole_repo_skips_subfolder_disk_read(client, app, db_path, monkeypatch):
    """A whole-repo job (key segment == branch_id) must NOT call subfolder_for_key
    — the gate detects whole-repo without a disk read (hot status-poll path)."""
    from api.job_model import JobType, Priority, TriggerType
    from api.job_store import JobStore

    _seed_wiki(_storage_dir(""), "WHOLE")
    store = JobStore(db_path=str(db_path))
    app.state.store = store
    root_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH)
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=root_key,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "branch": BRANCH})

    called = {"n": 0}
    real = wiki_storage.subfolder_for_key
    def _spy(key):
        called["n"] += 1
        return real(key)
    monkeypatch.setattr(wiki_storage, "subfolder_for_key", _spy)

    resp = await client.get(f"/api/wiki/status/{job.job_id}")
    assert resp.status_code == 200, resp.text
    assert called["n"] == 0, "whole-repo status must not read subfolder metadata"


async def test_status_corrupt_subfolder_metadata_503_no_leak(client, app, db_path):
    """A scoped job (params lack subfolder) whose generation.yaml carries a
    MISMATCHED init.subfolder is NOT trusted (cross-check vs the key segment).
    Rather than silently read the WHOLE-REPO wiki, status 503s — proving a
    corrupt scoped identity can never EXPOSE whole-repo pages."""
    from api.job_model import JobType, Priority, TriggerType
    from api.job_store import JobStore

    # A whole-repo wiki EXISTS with a distinctive marker that must NEVER leak.
    _seed_wiki(_storage_dir(""), "WHOLE-REPO-LEAK-MARKER")
    # The scoped dir carries a WRONG init.subfolder (inconsistent with the key).
    sd = _storage_dir(SUB)
    _seed_wiki(sd, "SCOPED", subfolder=SUB)
    gen = yaml.safe_load((sd / "generation.yaml").read_text())
    gen["init"]["subfolder"] = "wrong-scope"   # doesn't reconstruct the key
    (sd / "generation.yaml").write_text(yaml.safe_dump(gen), encoding="utf-8")

    store = JobStore(db_path=str(db_path))
    app.state.store = store
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=sub_key,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "branch": BRANCH})  # no subfolder in params

    resp = await client.get(f"/api/wiki/status/{job.job_id}")
    # 503 (not 500, not a whole-repo read) — the corrupt scope is refused.
    assert resp.status_code == 503, resp.text
    assert "WHOLE-REPO-LEAK-MARKER" not in resp.text


async def test_status_unsafe_subfolder_metadata_503_not_500(client, app, db_path):
    """init.subfolder with a traversal value → status 503 (scope_id raises in the
    cross-check → caught → unrecoverable → 503), proving recovery never 500s on
    unsafe metadata."""
    from api.job_model import JobType, Priority, TriggerType
    from api.job_store import JobStore

    sd = _storage_dir(SUB)
    _seed_wiki(sd, "SCOPED", subfolder=SUB)
    gen = yaml.safe_load((sd / "generation.yaml").read_text())
    gen["init"]["subfolder"] = "../escape"
    (sd / "generation.yaml").write_text(yaml.safe_dump(gen), encoding="utf-8")

    store = JobStore(db_path=str(db_path))
    app.state.store = store
    sub_key = make_repo_key(REPO_TYPE, OWNER, REPO, LANG, BRANCH, SUB)
    job = await store.create_job(
        job_type=JobType.GENERATE_WIKI, repo_key=sub_key,
        trigger=TriggerType.MANUAL, priority=Priority.HIGH,
        provider="claude-code-subscription",
        params={"owner": OWNER, "repo": REPO, "repo_type": REPO_TYPE,
                "language": LANG, "branch": BRANCH})

    resp = await client.get(f"/api/wiki/status/{job.job_id}")
    assert resp.status_code == 503, resp.text

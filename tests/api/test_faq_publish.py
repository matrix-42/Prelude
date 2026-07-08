"""S4 tests — citation gate, staged publication + reconcile, artifact render,
and the reserved-synthetic-module guards across every scanner.

Contract: docs/FAQ_DESIGN.md §3.5, §6 (steps 0/6/7), §7.2-7.3, §11. The gate
tests run against a REAL throwaway git repo (git show is the validator). Zero
LLM anywhere.
"""
import json
import os
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from api.faq_publish import (
    FAQ_MODULE,
    faq_page_relpath,
    faq_pages_dir,
    promote_staged,
    reconcile_artifacts,
    render_artifacts,
    validate_citations,
    write_staged,
)
from api.faq_store import FaqConfig, FAQStore, make_cluster_id

pytestmark = pytest.mark.integration

RK = "github__acme__shop__b-0011223344556677__en"
NOW = datetime.now(timezone.utc)
CFG = FaqConfig()


@pytest.fixture
def fstore(tmp_path):
    return FAQStore(db_path=str(tmp_path / "faq.db"))


@pytest.fixture
def repo(tmp_path):
    """Throwaway git repo: 10-line committed file + one untracked file."""
    rp = tmp_path / "clone"
    rp.mkdir()
    def git(*args):
        subprocess.run(["git", "-C", str(rp), *args], check=True,
                       capture_output=True)
    git("init", "-q")
    git("config", "user.email", "t@t"); git("config", "user.name", "t")
    src = rp / "src"; src.mkdir()
    (src / "TaxService.java").write_text(
        "\n".join(f"line {i}" for i in range(1, 11)) + "\n")
    git("add", "."); git("commit", "-qm", "init")
    (src / "Untracked.java").write_text("not committed\n")
    head = subprocess.run(["git", "-C", str(rp), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    return {"path": str(rp), "head": head}


def _md(cites: str) -> str:
    return ("# How is tax computed?\n\nThe rate comes from the rate table "
            f"({cites}).\n\nMore prose to pass the floor easily. " + "x" * 40)


# ---------------------------------------------------------------------------
# §7.3 — the citation gate
# ---------------------------------------------------------------------------

def test_gate_valid_citation_passes(repo):
    r = validate_citations(_md("src/TaxService.java:3"), repo["path"],
                           repo["head"])
    assert r.ok and r.valid == ["src/TaxService.java:3"]


def test_gate_valid_range_and_dedupe(repo):
    md = _md("src/TaxService.java:2-5 and again src/TaxService.java:2-5")
    r = validate_citations(md, repo["path"], repo["head"])
    assert r.ok and r.valid == ["src/TaxService.java:2-5"]


@pytest.mark.parametrize("cite,why", [
    ("src/Missing.java:3", "nonexistent file"),
    ("src/TaxService.java:99", "line out of range"),
    ("src/TaxService.java:5-99", "range end out of range"),
    ("src/Untracked.java:1", "untracked file absent from the commit blob"),
])
def test_gate_invalid_citation_fails(repo, cite, why):
    r = validate_citations(_md(cite), repo["path"], repo["head"])
    assert not r.ok, why
    assert r.invalid


def test_gate_traversal_rejected(repo):
    r = validate_citations(_md("../../etc/passwd.txt:1"), repo["path"],
                           repo["head"])
    assert not r.ok    # read_file_at_commit's _safe_repo_relpath rejects ..


def test_gate_zero_citations_fails(repo):
    r = validate_citations("# Q\n\nA purely uncited answer. " + "y" * 80,
                           repo["path"], repo["head"])
    assert not r.ok and r.reason == "no file:line citations"


# ---------------------------------------------------------------------------
# Pre-gate bare-citation repair (user decision 2026-07-08)
# ---------------------------------------------------------------------------

def test_repair_bare_filename_to_full_path(repo):
    """A real file cited by bare name is rewritten to its unique repo-relative
    path, so the gate then validates it (was: rejected as invalid)."""
    from api.faq_publish import repair_bare_citations
    md = _md("TaxService.java:3")
    assert not validate_citations(md, repo["path"], repo["head"]).ok  # before
    fixed, n = repair_bare_citations(md, repo["path"], repo["head"])
    assert n == 1 and "src/TaxService.java:3" in fixed
    assert validate_citations(fixed, repo["path"], repo["head"]).ok   # after


def test_repair_ambiguous_basename_left_untouched(repo, tmp_path):
    """Two files with the same basename → ambiguous → not repaired (the gate
    then judges the bare form, i.e. rejects it). Never guess."""
    from api.faq_publish import repair_bare_citations
    def git(*a):
        subprocess.run(["git", "-C", repo["path"], *a], check=True,
                       capture_output=True)
    other = os.path.join(repo["path"], "lib")
    os.makedirs(other)
    with open(os.path.join(other, "TaxService.java"), "w") as f:
        f.write("dup\n")
    git("add", "."); git("commit", "-qm", "dup")
    head = subprocess.run(["git", "-C", repo["path"], "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    fixed, n = repair_bare_citations(_md("TaxService.java:3"), repo["path"], head)
    assert n == 0                       # ambiguous → untouched


def test_repair_absent_basename_left_untouched(repo):
    from api.faq_publish import repair_bare_citations
    fixed, n = repair_bare_citations(_md("Nope.java:3"), repo["path"],
                                     repo["head"])
    assert n == 0


def test_repair_noop_when_path_already_full(repo):
    from api.faq_publish import repair_bare_citations
    md = _md("src/TaxService.java:3")
    fixed, n = repair_bare_citations(md, repo["path"], repo["head"])
    assert n == 0 and fixed == md


def test_gate_unanswerable_fails_closed(repo):
    r = validate_citations("UNANSWERABLE", repo["path"], repo["head"])
    assert not r.ok and r.unanswerable


def test_gate_floor_is_empty_guard_only(repo):
    # Short is FINE (user rule) — 80+ chars with one valid citation passes.
    md = "# Q\n\nSee src/TaxService.java:1 for the constant that answers this."
    md += " padding to clear eighty characters."
    r = validate_citations(md, repo["path"], repo["head"])
    assert r.ok
    assert not validate_citations("tiny", repo["path"], repo["head"]).ok


def test_gate_subfolder_prefix(repo):
    # Scoped wiki: citation is relative to the SUBFOLDER, validated at
    # <subfolder>/<path> in the commit (conflict-reconcile precedent).
    r = validate_citations(_md("TaxService.java:3"), repo["path"],
                           repo["head"], subfolder="src")
    assert r.ok


# ---------------------------------------------------------------------------
# §6 — staged publication + step-0 reconcile crash windows
# ---------------------------------------------------------------------------

def _seed(fstore, slug, status="served", hash_=None, rk=RK):
    cid = make_cluster_id(rk, slug)
    conn = sqlite3.connect(fstore._db_path)
    conn.execute(
        "INSERT INTO clusters (id, repo_key, slug, canonical, status,"
        " page_content_hash, freshness, first_seen, last_seen, created_at,"
        " updated_at) VALUES (?,?,?,?,?,?,9,?,?,?,?)",
        (cid, rk, slug, f"{slug}?", status, hash_,
         NOW.isoformat(), NOW.isoformat(), NOW.isoformat(), NOW.isoformat()))
    conn.commit(); conn.close()
    return cid


async def test_staged_write_never_touches_final(tmp_path, fstore):
    sd = str(tmp_path / "wiki"); os.makedirs(faq_pages_dir(sd))
    final = os.path.join(faq_pages_dir(sd), "q.md")
    with open(final, "w") as f:
        f.write("OLD")
    write_staged(sd, "q", "NEW CONTENT")
    assert open(final).read() == "OLD"          # r3 #1: final untouched
    promote_staged(sd, "q")
    assert open(final).read() == "NEW CONTENT"


async def test_reconcile_completes_committed_staged(tmp_path, fstore):
    """Crash between DB txn and os.replace → DB hash == staged → complete."""
    sd = str(tmp_path / "wiki")
    h = write_staged(sd, "q", "COMMITTED BODY")
    _seed(fstore, "q", hash_=h)
    out = await reconcile_artifacts(fstore, RK, sd, CFG)
    assert out["repaired"]["staged_completed"] == 1
    assert open(os.path.join(faq_pages_dir(sd), "q.md")).read() == \
        "COMMITTED BODY"
    assert out["missing_served"] == []


async def test_reconcile_discards_uncommitted_staged(tmp_path, fstore):
    """Crash before the DB txn → hash mismatch → staged discarded, old page
    + old metadata stay consistent."""
    sd = str(tmp_path / "wiki")
    _seed(fstore, "q", hash_="different-hash")
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    with open(os.path.join(faq_pages_dir(sd), "q.md"), "w") as f:
        f.write("OLD PAGE")
    write_staged(sd, "q", "NEVER COMMITTED")
    out = await reconcile_artifacts(fstore, RK, sd, CFG)
    assert out["repaired"]["staged_discarded"] == 1
    assert open(os.path.join(faq_pages_dir(sd), "q.md")).read() == "OLD PAGE"


async def test_reconcile_missing_served_page_flagged(tmp_path, fstore):
    """force_rebuild purge / crash-before-replace → served w/o file → top
    regen priority (defeats the idle LLM-skip, r4 #6)."""
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "gone")
    out = await reconcile_artifacts(fstore, RK, sd, CFG)
    assert out["missing_served"] == [cid]


async def test_reconcile_orphans_respect_derived_and_tombstones(tmp_path, fstore):
    sd = str(tmp_path / "wiki")
    pd = faq_pages_dir(sd); os.makedirs(pd)
    for stem in ("index", "rankings", "orphan", "tombstoned"):
        with open(os.path.join(pd, f"{stem}.md"), "w") as f:
            f.write("body")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("INSERT INTO tombstones VALUES (?, ?, ?, ?)",
                 (RK, faq_page_relpath("tombstoned"), NOW.isoformat(),
                  (NOW + timedelta(hours=48)).isoformat()))
    conn.commit(); conn.close()
    out = await reconcile_artifacts(fstore, RK, sd, CFG)
    assert out["repaired"]["orphans_removed"] == 1          # only "orphan"
    assert os.path.isfile(os.path.join(pd, "index.md"))     # derived kept
    assert os.path.isfile(os.path.join(pd, "rankings.md"))
    assert os.path.isfile(os.path.join(pd, "tombstoned.md"))  # r4 #1: kept


async def test_reconcile_deletes_due_tombstones(tmp_path, fstore):
    sd = str(tmp_path / "wiki")
    pd = faq_pages_dir(sd); os.makedirs(pd)
    with open(os.path.join(pd, "old.md"), "w") as f:
        f.write("body")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("INSERT INTO tombstones VALUES (?, ?, ?, ?)",
                 (RK, faq_page_relpath("old"),
                  (NOW - timedelta(hours=72)).isoformat(),
                  (NOW - timedelta(hours=24)).isoformat()))   # past due
    conn.commit(); conn.close()
    out = await reconcile_artifacts(fstore, RK, sd, CFG)
    assert out["repaired"]["tombstones_deleted"] == 1
    assert not os.path.exists(os.path.join(pd, "old.md"))
    assert await fstore.live_tombstone_paths(RK) == set()


# ---------------------------------------------------------------------------
# §6 step 7 — artifact render
# ---------------------------------------------------------------------------

async def _render_setup(tmp_path, fstore, *, latent_scores=True):
    sd = str(tmp_path / "wiki")
    pd = faq_pages_dir(sd); os.makedirs(pd)
    served = _seed(fstore, "how-tax", hash_="h1")
    with open(os.path.join(pd, "how-tax.md"), "w") as f:
        f.write("body")
    lat = _seed(fstore, "hot-latent", status="latent")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET score_7d=5, score_30d=5, score_100d=5"
                 " WHERE id IN (?, ?)", (served, lat))
    conn.commit(); conn.close()
    return sd, served, lat


async def test_render_index_first_rankings_latent_no_link(tmp_path, fstore):
    sd, served, lat = await _render_setup(tmp_path, fstore)
    out = await render_artifacts(fstore, RK, sd, CFG)
    assert out["rendered"] and out["served"] == 1
    manifest = json.load(open(os.path.join(sd, "modules", FAQ_MODULE,
                                           "manifest.json")))
    ids = [p["id"] for p in manifest["wiki_structure"]["pages"]]
    assert ids[:2] == ["index", "rankings"]                  # entry point first
    assert "how-tax" in ids
    assert all("filePaths" not in p
               for p in manifest["wiki_structure"]["pages"])  # never source-y
    idx = open(os.path.join(faq_pages_dir(sd), "index.md")).read()
    assert "[how-tax](./how-tax.md)" in idx and "rankings.md" in idx
    rk_md = open(os.path.join(faq_pages_dir(sd), "rankings.md")).read()
    # User amendment: boards rank PUBLISHED answers only; latent demand goes
    # to the clearly-labeled awaiting section at the bottom.
    assert "awaiting answers" in rk_md
    assert "hot-latent?" in rk_md
    assert "| 1 | how-tax? " in rk_md or "how-tax?" in rk_md  # served on board
    # generation.yaml got the faq revision (skill sync signature, codex A9)
    import yaml
    gen = yaml.safe_load(open(os.path.join(sd, "generation.yaml")))
    assert gen["faq"]["revision"] == out["revision"]


async def test_render_zero_served_still_renders_boards(tmp_path, fstore):
    """r4 #2-crit: an asked-about repo with no served pages still gets
    index + rankings — boards are never suppressed."""
    sd = str(tmp_path / "wiki")
    _seed(fstore, "only-latent", status="latent")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET score_7d=3, score_100d=3")
    conn.commit(); conn.close()
    out = await render_artifacts(fstore, RK, sd, CFG)
    assert out["rendered"] and out["served"] == 0
    rk_md = open(os.path.join(faq_pages_dir(sd), "rankings.md")).read()
    assert "No published FAQs in this window yet" in rk_md   # honest boards
    assert "only-latent?" in rk_md                           # awaiting section


async def test_render_include_latent_optout(tmp_path, fstore):
    sd, served, lat = await _render_setup(tmp_path, fstore)
    cfg = FaqConfig(ranking_include_latent=False)
    await render_artifacts(fstore, RK, sd, cfg)
    rk_md = open(os.path.join(faq_pages_dir(sd), "rankings.md")).read()
    assert "hot-latent?" not in rk_md                        # privacy opt-out


async def test_render_no_clusters_no_module(tmp_path, fstore):
    sd = str(tmp_path / "wiki")
    out = await render_artifacts(fstore, RK, sd, CFG)
    assert out == {"rendered": False, "reason": "no clusters"}
    assert not os.path.isdir(os.path.join(sd, "modules"))


async def test_render_revision_moves_on_rankings_change(tmp_path, fstore):
    sd, served, lat = await _render_setup(tmp_path, fstore)
    r1 = await render_artifacts(fstore, RK, sd, CFG)
    # A VISIBLE rankings change (latent drops out of the awaiting section)
    # must bump the revision so skills re-sync (r4 #7). Invisible score
    # shuffles that leave rendered bytes identical correctly do not.
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET score_7d=0, score_30d=0 WHERE id=?",
                 (lat,))
    conn.commit(); conn.close()
    r2 = await render_artifacts(fstore, RK, sd, CFG)
    assert r1["revision"] != r2["revision"]                  # r4 #7


# ---------------------------------------------------------------------------
# §3.5 — reserved-module guards across the scanners
# ---------------------------------------------------------------------------

def _wiki_with_faq(tmp_path, monkeypatch, *, faq_page_chars=100):
    """A wiki dir with one real module + the FAQ module, addressable via the
    storage API (PRELUDE root redirected into tmp). Returns (sd, real_key) —
    the REAL branch-hashed key, since the reader APIs recompute it from
    (owner, repo, ..., branch)."""
    monkeypatch.setenv("HOME", str(tmp_path))   # ~/.prelude under tmp
    from api import wiki_storage
    from api.job_model import make_repo_key
    real_key = make_repo_key("github", "acme", "shop", "en", "main")
    sd = wiki_storage.get_storage_dir_by_key(real_key)
    core = os.path.join(sd, "modules", "core")
    os.makedirs(os.path.join(core, "pages"), exist_ok=True)
    json.dump({"wiki_structure": {"pages": [
        {"id": "auth", "title": "Auth", "filePaths": ["src/Auth.java"]}]}},
        open(os.path.join(core, "manifest.json"), "w"))
    with open(os.path.join(core, "pages", "auth.md"), "w") as f:
        f.write("x" * 4000)
    faq = os.path.join(sd, "modules", FAQ_MODULE)
    os.makedirs(os.path.join(faq, "pages"), exist_ok=True)
    json.dump({"wiki_structure": {"pages": [
        {"id": "index", "title": "FAQ Index"},
        {"id": "how-tax", "title": "How is tax computed?"}]},
        "faq_module": True},
        open(os.path.join(faq, "manifest.json"), "w"))
    for stem in ("index", "how-tax"):
        with open(os.path.join(faq, "pages", f"{stem}.md"), "w") as f:
            f.write("s" * faq_page_chars)      # SHORT by design
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        f.write(f"init:\n  repo: shop\n  branch: main\n"
                f"git:\n  generated_at: '2026-07-01T00:00:00'\n"
                f"faq:\n  revision: abc123\n")
    return sd, real_key


def test_guard_read_page_sources_skips_faq(tmp_path, monkeypatch):
    _wiki_with_faq(tmp_path, monkeypatch)[0]
    from api.wiki_storage import read_page_sources
    src = read_page_sources("acme", "shop", "github", "en", branch="main")
    assert "core__auth" in src
    assert not any(k.startswith(f"{FAQ_MODULE}__") for k in src)


def test_guard_completion_audit_skips_short_faq_pages(tmp_path, monkeypatch):
    _, real_key = _wiki_with_faq(tmp_path, monkeypatch, faq_page_chars=90)
    from api.wiki_storage import audit_missing_pages
    missing = audit_missing_pages(real_key)
    # core__auth is 4000 chars (fine); the 90-char FAQ pages must NOT be
    # flagged (Trap A: they'd spawn generate-wiki backfills).
    assert missing == []


def test_guard_hygiene_never_rewrites_faq_pages(tmp_path, monkeypatch):
    sd, real_key = _wiki_with_faq(tmp_path, monkeypatch)
    faq_page = os.path.join(sd, "modules", FAQ_MODULE, "pages", "how-tax.md")
    dirty = "```markdown\n# looks dirty\n"      # would normally be repaired
    with open(faq_page, "w") as f:
        f.write(dirty)
    from api.jobs.generate_wiki import repair_page_hygiene
    repaired = repair_page_hygiene(real_key)
    assert open(faq_page).read() == dirty       # untouched
    assert not any(FAQ_MODULE in r for r in repaired)


def test_guard_read_manifest_still_serves_faq(tmp_path, monkeypatch):
    """The SERVING layer must keep shipping FAQ pages (that's the whole
    point) — and expose the combined sync revision."""
    _wiki_with_faq(tmp_path, monkeypatch)[0]
    from api.wiki_storage import read_manifest
    m = read_manifest("acme", "shop", "github", "en", branch="main")
    ids = {p["id"] for p in m["wiki_structure"]["pages"]}
    assert f"{FAQ_MODULE}__how-tax" in ids and f"{FAQ_MODULE}__index" in ids
    assert m["revision"].endswith("+faq:abc123")             # codex A9


def test_guard_cross_module_selector_ignores_faq_only(tmp_path, monkeypatch):
    """A wiki whose only modules/ child is prelude-faq is NOT multi-module."""
    monkeypatch.setenv("HOME", str(tmp_path))
    from api import wiki_storage
    sd = wiki_storage.get_storage_dir_by_key(RK)
    os.makedirs(os.path.join(sd, "modules", FAQ_MODULE, "pages"))
    os.makedirs(os.path.join(sd, "pages"))
    with open(os.path.join(sd, "pages", "architecture-overview.md"), "w") as f:
        f.write("x")
    from api.jobs.stale_update import _select_cross_module_pages
    import asyncio

    class _J:  # early-return path never touches the job
        job_id = "j"; repo_key = RK

        @staticmethod
        def params_dict():
            return {}
    got = asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
        _select_cross_module_pages(
            job=_J(), repo_path=str(tmp_path), storage_dir=sd, commits=[],
            changed_files=[], module_updates=[], since_sha="a", head="b",
            max_cross=5))
    assert got == []


def test_guard_discover_modules_renames_reserved_source_dir(tmp_path):
    from api.wiki_modules import discover_modules
    src = tmp_path / "repo" / "prelude-faq"
    src.mkdir(parents=True)
    for i in range(30):
        (src / f"f{i}.py").write_text("x = 1\n")
    mods = discover_modules(tmp_path / "repo", min_files=5)
    names = [m["name"] for m in mods]
    assert "prelude-faq" not in names and "prelude-faq-src" in names


# ---------------------------------------------------------------------------
# §11 — conflict handoff (deterministic side)
# ---------------------------------------------------------------------------

class _FakeConflictStore:
    def __init__(self):
        self.resolutions = []

    async def resolve_conflict(self, cid, *, status, job_id, resolution,
                               **kw):
        self.resolutions.append((cid, status, resolution))


class _FakeJob:
    job_id = "job-1"


class _FakeConflict:
    def __init__(self, cid, page_id, rk=RK):
        self.id = cid
        self.page_id = page_id
        self.repo_key = rk


async def test_handoff_cluster_conflict_stays_pending(fstore, monkeypatch):
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", fstore._db_path)
    cid = _seed(fstore, "how-tax")
    from api.jobs.conflict_reconcile import _handoff_faq_conflict
    store = _FakeConflictStore()
    done = await _handoff_faq_conflict(
        store, _FakeJob(), _FakeConflict(7, "prelude-faq__how-tax"))
    assert done is False                        # stays pending (r2 #4)
    assert store.resolutions == []
    row = await fstore.get_cluster(cid)
    assert json.loads(row["pending_conflict_ids"]) == [7]
    assert "conflict" in json.loads(row["regen_reasons"])
    # Duplicate handoff next night: no double-append.
    await _handoff_faq_conflict(
        store, _FakeJob(), _FakeConflict(7, "prelude-faq__how-tax"))
    row = await fstore.get_cluster(cid)
    assert json.loads(row["pending_conflict_ids"]) == [7]


async def test_handoff_index_conflict_rerenders_and_resolves(fstore, monkeypatch):
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", fstore._db_path)
    from api.jobs.conflict_reconcile import _handoff_faq_conflict
    from api.conflict_model import ConflictStatus
    store = _FakeConflictStore()
    done = await _handoff_faq_conflict(
        store, _FakeJob(), _FakeConflict(9, "prelude-faq__index"))
    assert done is True
    assert store.resolutions[0][1] == ConflictStatus.RESOLVED_FIXED
    conn = sqlite3.connect(fstore._db_path)
    conn.row_factory = sqlite3.Row
    assert conn.execute("SELECT rerender_needed FROM repo_state"
                        " WHERE repo_key=?", (RK,)).fetchone()[0] == 1
    conn.close()


async def test_handoff_unknown_slug_dismissed(fstore, monkeypatch):
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", fstore._db_path)
    from api.jobs.conflict_reconcile import _handoff_faq_conflict
    from api.conflict_model import ConflictStatus
    store = _FakeConflictStore()
    done = await _handoff_faq_conflict(
        store, _FakeJob(), _FakeConflict(11, "prelude-faq__no-such"))
    assert done is True
    assert store.resolutions[0][1] == ConflictStatus.DISMISSED_INVALID


# ---------------------------------------------------------------------------
# S4R (codex review) regression tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("md_frag,expect_ok,why", [
    ("see https://x.test/src/TaxService.java:3 online", False,
     "URL is ignored, leaving zero citations"),
    ("version 1.2:3 changed things", False,
     "numeric-extension prose ignored → zero citations"),
    ("?file=src/TaxService.java:3", False, "query fragment ignored"),
])
def test_s4r2_gate_ignores_urls_and_versions(repo, md_frag, expect_ok, why):
    md = "# Q\n\n" + md_frag + " padding padding padding padding padding pad."
    r = validate_citations(md, repo["path"], repo["head"])
    assert r.ok is expect_ok, why
    assert not r.invalid                       # ignored, not invalid


def test_s4r2_gate_url_does_not_reject_valid_page(repo):
    # A URL with :port beside a REAL citation must not poison the page.
    md = _md("src/TaxService.java:3") + "\nDocs: https://example.test:8443/x"
    r = validate_citations(md, repo["path"], repo["head"])
    assert r.ok and r.valid == ["src/TaxService.java:3"]


def test_s4r2_gate_windows_path_is_invalid_not_truncated(repo):
    # C:\src\TaxService.java:3 must NOT become TaxService.java:3-with-basename.
    md = _md(r"C:\src\TaxService.java:3")
    r = validate_citations(md, repo["path"], repo["head"])
    assert not r.ok and r.invalid              # malformed attempt fails closed


def test_s4r8_gate_exposes_bare_cited_paths(repo):
    md = _md("src/TaxService.java:3 and src/TaxService.java:5-7")
    r = validate_citations(md, repo["path"], repo["head"])
    assert r.ok
    assert r.cited_paths == ["src/TaxService.java"]   # bare, deduped


def test_s4r3_migration_adds_columns_to_old_db(tmp_path):
    """A faq.db created WITHOUT the later columns gains them on open."""
    db = str(tmp_path / "old-faq.db")
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE clusters (
        id TEXT PRIMARY KEY, repo_key TEXT NOT NULL, slug TEXT NOT NULL,
        canonical TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'latent',
        pinned INTEGER NOT NULL DEFAULT 0, grace_until TEXT,
        freshness REAL NOT NULL DEFAULT 0,
        uniq_sessions_100d INTEGER NOT NULL DEFAULT 0,
        first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE intake_ledger (
        event_id TEXT PRIMARY KEY, repo_key TEXT NOT NULL,
        interaction_id TEXT NOT NULL, question TEXT NOT NULL,
        session_id TEXT, occurred_at TEXT NOT NULL, staged_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending', done_run_id TEXT)""")
    conn.execute("""CREATE TABLE merge_decisions (
        run_id TEXT NOT NULL, seq INTEGER NOT NULL,
        decision_json TEXT NOT NULL, applied INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL, PRIMARY KEY (run_id, seq))""")
    conn.commit(); conn.close()
    store = FAQStore(db_path=db)               # migration runs here
    conn = sqlite3.connect(db)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(clusters)")}
    assert {"cited_files", "regen_reasons", "pending_conflict_ids",
            "page_content_hash", "no_grace"} <= cols
    assert "repo_key" in {r[1] for r in
                          conn.execute("PRAGMA table_info(merge_decisions)")}
    conn.close()


async def test_s4r5_zero_cluster_render_cleans_up_module(tmp_path, fstore):
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "gone-soon")
    pd = faq_pages_dir(sd); os.makedirs(pd)
    for stem in ("index", "rankings", "gone-soon"):
        with open(os.path.join(pd, f"{stem}.md"), "w") as f:
            f.write("x")
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        f.write("init:\n  repo: shop\nfaq:\n  revision: oldrev\n")
    # Everything archived → zero active clusters.
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET status='archived'")
    conn.commit(); conn.close()
    out = await render_artifacts(fstore, RK, sd, CFG)
    assert out["rendered"] is False and "cleaned" in out["reason"]
    assert not os.path.isdir(os.path.join(sd, "modules", FAQ_MODULE))
    import yaml
    gen = yaml.safe_load(open(os.path.join(sd, "generation.yaml")))
    assert not gen["faq"]["revision"]           # skills drop dead entries


def test_s4r6_synthetic_root_reserved_repo_name(tmp_path):
    from api.wiki_modules import ensure_modules
    mods = ensure_modules(tmp_path, [], "prelude-faq")
    assert mods[0]["name"] == "prelude-faq-src"
    assert mods[0].get("synthetic_root")


# ---------------------------------------------------------------------------
# UI-FAQ (task #51) — wiki-view placement (codex-consulted design)
# ---------------------------------------------------------------------------

def _ui_wiki(tmp_path, monkeypatch, *, with_arch=True, with_rankings=True,
             with_faq_pages=True, with_module=True):
    monkeypatch.setenv("HOME", str(tmp_path))
    from api import wiki_storage
    from api.job_model import make_repo_key
    rk = make_repo_key("github", "acme", "shop", "en", "main")
    sd = wiki_storage.get_storage_dir_by_key(rk)
    os.makedirs(os.path.join(sd, "pages"), exist_ok=True)
    with open(os.path.join(sd, "generation.yaml"), "w") as f:
        f.write("init:\n  repo: shop\n  branch: main\n")
    if with_arch:
        with open(os.path.join(sd, "pages", "architecture-overview.md"), "w") as f:
            f.write("# Arch\nbody")
    faq = os.path.join(sd, "modules", "prelude-faq", "pages")
    if with_rankings or with_faq_pages:
        os.makedirs(faq, exist_ok=True)
        with open(os.path.join(faq, "index.md"), "w") as f:
            f.write("# FAQ Index\n")
    if with_rankings:
        with open(os.path.join(faq, "rankings.md"), "w") as f:
            f.write("# FAQ Rankings\nboards")
    if with_faq_pages:
        for slug, canon in (("how-tax", "How is tax computed?"),
                            ("how-auth", "How does auth work?")):
            with open(os.path.join(faq, f"{slug}.md"), "w") as f:
                f.write(f"# {canon}\nanswer body")
        json.dump({"wiki_structure": {"pages": [
            {"id": "index", "title": "FAQ Index"},
            {"id": "rankings", "title": "FAQ Rankings"},
            {"id": "how-auth", "title": "How does auth work?"},
            {"id": "how-tax", "title": "How is tax computed?"}]}},
            open(os.path.join(sd, "modules", "prelude-faq",
                              "manifest.json"), "w"))
    if with_module:
        core = os.path.join(sd, "modules", "core", "pages")
        os.makedirs(core, exist_ok=True)
        with open(os.path.join(core, "page-1.md"), "w") as f:
            f.write("# Core P1\nbody")
    from api.wiki_storage import read_full_wiki_multi
    return read_full_wiki_multi("acme", "shop", "github", "en", branch="main")


def test_ui_faq_section_order_and_exclusions(tmp_path, monkeypatch):
    w = _ui_wiki(tmp_path, monkeypatch)
    ws = w["wiki_structure"]
    roots = ws["rootSections"]
    # Order: repo section first, FAQ second (above modules), modules after.
    assert roots[0] == "__repo__" and roots[1] == "prelude-faq"
    assert any(r not in ("__repo__", "prelude-faq") for r in roots)
    secs = {s["id"]: s for s in ws["sections"]}
    # Rankings sits ADJACENT below Architecture Overview in the repo section.
    assert secs["__repo__"]["pages"] == [
        "__repo__architecture-overview", "prelude-faq__rankings"]
    # FAQ section: manifest order, canonical titles, index+rankings excluded.
    assert secs["prelude-faq"]["title"] == "FAQ"
    assert secs["prelude-faq"]["pages"] == [
        "prelude-faq__how-auth", "prelude-faq__how-tax"]
    titles = {p["id"]: p["title"] for p in ws["pages"]}
    assert titles["prelude-faq__how-tax"] == "How is tax computed?"
    ids = [p["id"] for p in ws["pages"]]
    assert len(ids) == len(set(ids))            # no duplicate page ids
    assert "prelude-faq__index" not in ids      # index hidden like modules


def test_ui_faq_absent_when_no_faq_module(tmp_path, monkeypatch):
    w = _ui_wiki(tmp_path, monkeypatch, with_rankings=False,
                 with_faq_pages=False)
    ws = w["wiki_structure"]
    assert "prelude-faq" not in ws["rootSections"]
    assert all("prelude-faq" not in p["id"] for p in ws["pages"])


def test_ui_faq_only_wiki_no_arch(tmp_path, monkeypatch):
    # Edge (codex checklist): FAQ exists but no architecture page and no
    # other modules — FAQ section still renders; no crash; rankings entry
    # rides the repo section which then contains only the rankings page.
    w = _ui_wiki(tmp_path, monkeypatch, with_arch=False, with_module=False)
    ws = w["wiki_structure"]
    secs = {s["id"]: s for s in ws["sections"]}
    assert secs["__repo__"]["pages"] == ["prelude-faq__rankings"]
    assert secs["prelude-faq"]["pages"] == [
        "prelude-faq__how-auth", "prelude-faq__how-tax"]


def test_publish_strips_preamble_and_places_variants_before_footer():
    from api.faq_publish import (_also_asked_block, _insert_before_footer,
                                 _strip_faq_preamble)
    md = ("Now I have everything verified to write the FAQ answer.\n\n"
          "# How does X work?\n\n## Answer\n\nBody (src/a.py:1).\n\n"
          "## Sources\n\n- `src/a.py:1` — thing\n\n"
          "> Verified against source at `abc`. The source code is the truth —\n"
          "> re-verify before relying on this answer.\n")
    stripped = _strip_faq_preamble(md)
    assert stripped.startswith("# How does X work?")        # narration gone
    assert _strip_faq_preamble(stripped) == stripped        # idempotent
    block = _also_asked_block("How does X work?",
                              ["how does x work?",          # canonical dup
                               "why is X configured this way?"])
    assert "why is X configured this way?" in block
    final = _insert_before_footer(stripped, block)
    assert final.index("## Also asked") < final.index("> Verified")


# ---------------------------------------------------------------------------
# Step 6.5 — deterministic Also-asked refresh below the rewrite threshold
# (user rule: a phrasing merged into a served cluster appears on its page at
# the NEXT nightly run; the LLM answer rewrite still waits for
# min_new_variants_for_rewrite)
# ---------------------------------------------------------------------------

_PAGE = ("# How is tax computed?\n\n## Answer\n\nBody (src/a.py:1).\n\n"
         "## Sources\n\n- `src/a.py:1` — thing\n\n"
         "> Verified against source at `abc`. The source code is the truth —\n"
         "> re-verify before relying on this answer.\n")


def _add_variant_row(fstore, cid, text, count=1, first_seen=None, rk=RK):
    import hashlib
    ts = (first_seen or NOW).isoformat()
    conn = sqlite3.connect(fstore._db_path)
    conn.execute(
        "INSERT INTO variants (repo_key, text_hash, norm_text, cluster_id,"
        " question, count, first_seen, last_seen) VALUES (?,?,?,?,?,?,?,?)",
        (rk, hashlib.sha256(text.encode()).hexdigest(), text.lower(), cid,
         text, count, ts, ts))
    conn.commit(); conn.close()


def test_replace_also_asked_swap_insert_remove():
    from api.faq_publish import _also_asked_block, _replace_also_asked
    block = _also_asked_block("How is tax computed?", ["Is tax table-driven?"])
    # insert when absent — lands before the footer
    with_block = _replace_also_asked(_PAGE, block)
    assert "- Is tax table-driven?" in with_block
    assert with_block.index("## Also asked") < with_block.index("> Verified")
    # swap: a new variant set REPLACES the old section (no duplication)
    block2 = _also_asked_block("How is tax computed?",
                               ["Is tax table-driven?", "Who sets the rate?"])
    swapped = _replace_also_asked(with_block, block2)
    assert swapped.count("## Also asked") == 1
    assert "- Who sets the rate?" in swapped
    # remove: empty block drops the section, footer intact
    removed = _replace_also_asked(swapped, "")
    assert "## Also asked" not in removed
    assert "> Verified" in removed
    # idempotent
    assert _replace_also_asked(swapped, block2) == swapped


async def test_refresh_new_variant_appears_below_threshold(tmp_path, fstore):
    """USER SCENARIO: a later similar question is merged into an old served
    cluster (real attach_variant path) → the page shows it on the next run,
    WITHOUT an LLM rewrite and WITHOUT consuming the rewrite trigger."""
    from api.faq_publish import refresh_variant_blocks
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "how-tax")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET variants_at_write = 1,"
                 " canonical = 'How is tax computed?' WHERE id = ?", (cid,))
    conn.commit(); conn.close()
    _add_variant_row(fstore, cid, "How is tax computed?", count=3)
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    with open(os.path.join(faq_pages_dir(sd), "how-tax.md"), "w") as f:
        f.write(_PAGE)
    # the merge decision path: LLM said merge_into_existing_cluster
    await fstore.attach_variant(cid, RK, "Is the tax rate table-driven?",
                                event_id=None, run_id="r1",
                                now_iso=NOW.isoformat())
    n = await refresh_variant_blocks(fstore, RK, sd, CFG)
    assert n == 1
    body = open(os.path.join(faq_pages_dir(sd), "how-tax.md")).read()
    assert "- Is the tax rate table-driven?" in body
    assert body.index("## Also asked") < body.index("> Verified")
    row = await fstore.get_cluster(cid)
    import hashlib
    assert row["page_content_hash"] == \
        hashlib.sha256(body.encode()).hexdigest()   # staged protocol held
    assert row["variants_at_write"] == 1            # rewrite trigger intact
    # second run: content identical → no-op (no hash churn)
    assert await refresh_variant_blocks(fstore, RK, sd, CFG) == 0


async def test_refresh_respects_demotion_race(tmp_path, fstore, monkeypatch):
    """update_page_hash revalidates served in-txn: a concurrent demotion
    discards the staged file and leaves the final page untouched."""
    from api import faq_publish as fp
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "how-tax")
    _add_variant_row(fstore, cid, "Is the tax rate table-driven?")
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    with open(os.path.join(faq_pages_dir(sd), "how-tax.md"), "w") as f:
        f.write(_PAGE)

    async def _demoted(cluster_id, page_content_hash):
        return False
    monkeypatch.setattr(fstore, "update_page_hash", _demoted)
    n = await fp.refresh_variant_blocks(fstore, RK, sd, CFG)
    assert n == 0
    assert open(os.path.join(faq_pages_dir(sd), "how-tax.md")).read() == _PAGE
    assert not os.path.exists(
        os.path.join(faq_pages_dir(sd), "how-tax.md.staged"))


async def test_refresh_skips_missing_and_unserved(tmp_path, fstore):
    from api.faq_publish import refresh_variant_blocks
    sd = str(tmp_path / "wiki")
    cid_l = _seed(fstore, "latent-q", status="latent")
    _add_variant_row(fstore, cid_l, "some new phrasing")
    _seed(fstore, "no-file")           # served but page missing → regen path
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    assert await refresh_variant_blocks(fstore, RK, sd, CFG) == 0


async def test_variant_texts_deterministic_order(fstore):
    """Count ties break on (first_seen, text_hash) — otherwise the refresh
    would reorder the block between runs and thrash page_content_hash."""
    from datetime import timedelta
    cid = _seed(fstore, "how-tax")
    _add_variant_row(fstore, cid, "b variant", count=2,
                     first_seen=NOW + timedelta(seconds=2))
    _add_variant_row(fstore, cid, "a variant", count=2, first_seen=NOW)
    _add_variant_row(fstore, cid, "top variant", count=5)
    got = await fstore.variant_texts(cid)
    assert got == ["top variant", "a variant", "b variant"]
    assert got == await fstore.variant_texts(cid)   # stable


async def test_refresh_does_not_consume_rewrite_trigger(tmp_path, fstore):
    """Interplay: the deterministic refresh must NOT satisfy the LLM-rewrite
    trigger — once new variants reach min_new_variants_for_rewrite, the page
    is still selected with kind='variants' even after a refresh ran."""
    from types import SimpleNamespace
    from api.faq_publish import refresh_variant_blocks
    from api.jobs.faq_maintenance import _select_pages
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "how-tax")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET variants_at_write = 1 WHERE id = ?",
                 (cid,))
    conn.commit(); conn.close()
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    with open(os.path.join(faq_pages_dir(sd), "how-tax.md"), "w") as f:
        f.write(_PAGE)
    _add_variant_row(fstore, cid, "How is tax computed?", count=3)
    sm = SimpleNamespace(admissions=[])
    rec = {"missing_served": []}
    # 1 new variant: refresh fires, LLM rewrite does not (below threshold 3)
    _add_variant_row(fstore, cid, "Is the tax rate table-driven?")
    assert await refresh_variant_blocks(fstore, RK, sd, CFG) == 1
    assert [s for s in await _select_pages(fstore, RK, sm, rec, CFG)
            if s["kind"] == "variants"] == []
    # 3 new variants total: rewrite trigger fires DESPITE the earlier refresh
    _add_variant_row(fstore, cid, "Where does the tax rate come from?")
    _add_variant_row(fstore, cid, "Who computes tax at checkout?")
    assert await refresh_variant_blocks(fstore, RK, sd, CFG) == 1
    sel = await _select_pages(fstore, RK, sm, rec, CFG)
    assert {"cluster_id": cid, "kind": "variants", "route": 1,
            "victim_id": None} in sel


async def test_render_index_lists_variants_for_findability(tmp_path, fstore):
    """USER GAP REPORT: a later-merged phrasing sharing no keywords with the
    canonical must be findable from the index (skill fast path matches the
    index, not page bodies). Index rows carry up to 3 canonical-deduped
    alternate phrasings."""
    from api.faq_publish import _render_index
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "how-tax")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET canonical = 'How is tax computed?',"
                 " page_content_hash = ? WHERE id = ?",
                 (__import__('hashlib').sha256(b'body').hexdigest(), cid))
    conn.commit(); conn.close()
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    with open(os.path.join(faq_pages_dir(sd), "how-tax.md"), "w") as f:
        f.write("body")
    _add_variant_row(fstore, cid, "How is tax computed?", count=9)  # = canonical
    _add_variant_row(fstore, cid, "Where does the levy percentage come from?",
                     count=5)                        # no shared keywords!
    _add_variant_row(fstore, cid, "Is the rate table-driven?", count=4)
    _add_variant_row(fstore, cid, "Who sets checkout charges?", count=3)
    _add_variant_row(fstore, cid, "fifth phrasing over the cap?", count=1)
    out = await render_artifacts(fstore, RK, sd, CFG)
    assert out["rendered"]
    idx = open(os.path.join(faq_pages_dir(sd), "index.md")).read()
    assert "| Question | Also asked | Page |" in idx
    row = next(ln for ln in idx.splitlines() if "how-tax" in ln)
    assert "Where does the levy percentage come from?" in row
    assert "Is the rate table-driven?" in row
    assert "Who sets checkout charges?" in row
    assert row.count("How is tax computed?") == 1     # canonical not repeated
    assert "fifth phrasing" not in row                # cap 3


def test_display_norm_folds_articles_case_punct():
    """USER anti-bloat rule: an added article / punctuation / case change is
    NEVER a second phrasing."""
    from api.faq_publish import _display_norm, _distinct_phrasings
    assert _display_norm("How is THE tax computed?") == \
        _display_norm("how is tax computed")
    assert _display_norm("Is a rate table-driven?!") == \
        _display_norm("is rate table driven")
    rows = [
        {"question": "How is the tax computed?", "count": 5},
        {"question": "how is tax computed", "count": 4},     # same group: 9
        {"question": "Where does the levy percentage come from?", "count": 6},
        {"question": "Is the rate table-driven?", "count": 2},
    ]
    out = _distinct_phrasings("What charge applies at checkout?", rows, 8)
    # folded group (9) outranks levy (6); representative = most-asked raw
    assert out == ["How is the tax computed?",
                   "Where does the levy percentage come from?",
                   "Is the rate table-driven?"]
    # canonical's own group is excluded
    out2 = _distinct_phrasings("How is tax computed?", rows, 8)
    assert out2[0] == "Where does the levy percentage come from?"
    assert all("tax computed" not in q for q in out2)
    # cap honored
    assert _distinct_phrasings("x?", rows, 1) == ["How is the tax computed?"]


async def test_refresh_and_index_use_folded_phrasings(tmp_path, fstore):
    """End-to-end display fold: near-dup variants collapse on BOTH surfaces
    (page Also-asked block + index Also-asked column)."""
    from api.faq_publish import refresh_variant_blocks
    sd = str(tmp_path / "wiki")
    cid = _seed(fstore, "how-tax")
    conn = sqlite3.connect(fstore._db_path)
    conn.execute("UPDATE clusters SET canonical = 'How is tax computed?',"
                 " page_content_hash = ? WHERE id = ?",
                 (__import__('hashlib').sha256(_PAGE.encode()).hexdigest(),
                  cid))
    conn.commit(); conn.close()
    os.makedirs(faq_pages_dir(sd), exist_ok=True)
    with open(os.path.join(faq_pages_dir(sd), "how-tax.md"), "w") as f:
        f.write(_PAGE)
    _add_variant_row(fstore, cid, "How is THE tax computed?", count=7)  # near-dup of canonical
    _add_variant_row(fstore, cid, "Where does the levy percentage come from?",
                     count=3)
    _add_variant_row(fstore, cid, "where does the levy percentage come from",
                     count=2)                                  # near-dup of ^
    assert await refresh_variant_blocks(fstore, RK, sd, CFG) == 1
    body = open(os.path.join(faq_pages_dir(sd), "how-tax.md")).read()
    assert body.count("levy percentage") == 1        # folded to one entry
    assert "THE tax computed" not in body            # canonical near-dup gone
    out = await render_artifacts(fstore, RK, sd, CFG)
    idx = open(os.path.join(faq_pages_dir(sd), "index.md")).read()
    row = next(ln for ln in idx.splitlines() if "how-tax" in ln)
    assert row.count("levy percentage") == 1
    assert "THE tax computed" not in row


async def _report_time_mark(fstore, repo_key, page_id, conflict_id):
    """Mirror of the report-endpoint FAQ handoff (api.py): resolve slug→
    cluster, add the 'conflict' regen reason iff not already pending."""
    import json as _j
    slug = page_id[len("prelude-faq__"):]
    cl = await fstore.get_cluster_by_slug(repo_key, slug)
    if cl is not None and conflict_id not in _j.loads(
            cl["pending_conflict_ids"] or "[]"):
        await fstore.add_regen_reason(cl["id"], "conflict",
                                      conflict_id=conflict_id)


async def test_dual_handoff_paths_converge_identically(fstore, monkeypatch):
    """User concern: the conflict→FAQ handoff exists in TWO places (report
    endpoint + conflict_reconcile). This proves the duplication is SAFE —
    both orders converge to the same correct state: the conflict id appears
    exactly once, reason 'conflict' once, and the reconcile path leaves it
    PENDING (FAQ resolves on publish), never double-resolved."""
    import json as _j
    monkeypatch.setenv("PRELUDE_FAQ_DB_PATH", fstore._db_path)
    from api.jobs.conflict_reconcile import _handoff_faq_conflict

    # --- Order 1: report-time FIRST, reconcile SECOND ---
    cid = _seed(fstore, "how-tax")
    await _report_time_mark(fstore, RK, "prelude-faq__how-tax", 7)
    row = await fstore.get_cluster(cid)
    assert _j.loads(row["pending_conflict_ids"]) == [7]
    assert "conflict" in _j.loads(row["regen_reasons"])
    store = _FakeConflictStore()
    done = await _handoff_faq_conflict(
        store, _FakeJob(), _FakeConflict(7, "prelude-faq__how-tax"))
    assert done is False                         # still pending, not resolved
    assert store.resolutions == []               # reconcile did NOT resolve
    row = await fstore.get_cluster(cid)
    assert _j.loads(row["pending_conflict_ids"]) == [7]   # NO double-append
    assert _j.loads(row["regen_reasons"]) == ["conflict"] # single reason

    # --- Order 2: reconcile FIRST, report-time SECOND (fresh cluster) ---
    cid2 = _seed(fstore, "how-auth")
    store2 = _FakeConflictStore()
    await _handoff_faq_conflict(
        store2, _FakeJob(), _FakeConflict(9, "prelude-faq__how-auth"))
    await _report_time_mark(fstore, RK, "prelude-faq__how-auth", 9)
    row2 = await fstore.get_cluster(cid2)
    assert _j.loads(row2["pending_conflict_ids"]) == [9]  # converged, once
    assert _j.loads(row2["regen_reasons"]) == ["conflict"]

    # --- Two DIFFERENT conflicts on one cluster accumulate (both kept) ---
    await _report_time_mark(fstore, RK, "prelude-faq__how-tax", 8)
    row = await fstore.get_cluster(cid)
    assert sorted(_j.loads(row["pending_conflict_ids"])) == [7, 8]

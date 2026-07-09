#!/usr/bin/env python3
"""LIFE 3-phase lifecycle e2e on the target wiki (task #50).

Phase 1 (this driver, `p1`): mass REAL-question usage with weight-pattern
variety, gradually filling the 7/30/100d boards; >40 served pages; latent >
served. Pauses (exits) at each board-full breakpoint so the operator (me)
runs the codex check + breakpoint report, then re-invokes `p1` to continue.
Ledger: docs/FAQ_LIFE_LEDGER.json (fully resumable). Results append to
docs/FAQ_E2E_RESULTS.md via the matrix driver's log().
"""
import json, os, random, sys, time, uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))
import faq_matrix_driver as m

RK = os.environ["PRELUDE_E2E_REPO_KEY"]          # e.g. github__owner__repo__b-<16hex>__en
LEDGER = "docs/FAQ_LIFE_LEDGER.json"
QFILE = "docs/FAQ_LIFE_QUESTIONS.txt"
rng = random.Random(42)


def led():
    if os.path.exists(LEDGER):
        return json.load(open(LEDGER))
    return {"used": 0, "breakpoints": [], "phase": 1, "runs": 0}


def save(st):
    json.dump(st, open(LEDGER, "w"), indent=1)


def ident(session, actor):
    return {"repo_key": RK, "repo_name": RK.split("__")[2], "repo_owner": RK.split("__")[1],
            "branch": "main", "subfolder": "", "installation_id": "faq-life",
            "machine_id": "m-life", "actor_id": actor, "session_id": session,
            "session_provenance": "best_effort_local", "skill_version": "2.1.0"}


def ask(q, session, actor, days_ago=0, spread=True):
    iid = f"life-{uuid.uuid4().hex[:10]}"
    # BP1 fix: same-day patterns must stay within ONE local day — a random
    # multi-hour spread crossed date boundaries and split the per-day cap.
    mins = rng.randint(0, 600) if spread and days_ago else rng.randint(0, 59)
    occ = (datetime.now(timezone.utc) - timedelta(days=days_ago,
           minutes=mins)).isoformat()
    st, d = m.http("POST", f"{m.BACKEND}/api/analytics/interactions/start", {
        "event_id": str(uuid.uuid4()), "interaction_id": iid,
        "occurred_at": occ, "identity": ident(session, actor),
        "question": q, "question_kind": "initial"})
    assert st in (200, 201, 202), (st, d)
    m.http("POST", f"{m.BACKEND}/api/analytics/interactions/{iid}/finish", {
        "event_id": str(uuid.uuid4()), "occurred_at": occ,
        "identity": ident(session, actor), "outcome": "completed"})


def seed_batch(qs, start_idx):
    """Weight-pattern traversal per question index."""
    for i, q in enumerate(qs):
        k = (start_idx + i) % 5
        if k == 0:      # multi-user hot: 4 users, today
            for u in range(4):
                ask(q, f"s{start_idx+i}-{u}", f"user{u}")
        elif k == 1:    # single-user spam: capped, stays weak
            for _ in range(6):
                ask(q, f"spam-{start_idx+i}", "spammer")
        elif k == 2:    # cross-day decay: 3 users across 5/20/60 days ago
            for u, d in ((0, 5), (1, 20), (2, 60)):
                ask(q, f"cd-{start_idx+i}-{u}", f"user{u}", days_ago=d)
        elif k == 3:    # two-user warm: passes gate barely
            for u in range(2):
                ask(q, f"warm-{start_idx+i}-{u}", f"user{u}")
                ask(q, f"warm-{start_idx+i}-{u}", f"user{u}")
        else:           # one-off: latent fodder
            ask(q, f"solo-{start_idx+i}", "loner")


def boards():
    r = m.http("GET", f"{m.BACKEND}/api/faq/{RK}/rankings")[1]["windows"]
    return {w: len(r.get(w, [])) for w in ("7d", "30d", "100d")}


def counts():
    cs = m.http("GET", f"{m.BACKEND}/api/faq/{RK}")[1]["clusters"]
    served = sum(1 for c in cs if c["status"] == "served")
    latent = sum(1 for c in cs if c["status"] == "latent")
    return served, latent, len(cs)


def p1():
    m.RK, m.BRANCH = RK, "main"   # matrix log helpers reuse
    qs = [q.strip() for q in open(QFILE) if q.strip()]
    st = led()
    while True:
        if st["used"] >= len(qs):
            m.log("LIFE.P1-question-bank-exhausted", False,
                  f"used={st['used']}")
            break
        batch = qs[st["used"]:st["used"] + 15]
        seed_batch(batch, st["used"])
        st["used"] += len(batch)
        jid, status = m.run_maintenance(max_wait=3600)
        st["runs"] += 1
        served, latent, total = counts()
        b = boards()
        line = (f"run#{st['runs']} {status} used={st['used']} served={served} "
                f"latent={latent} boards={b}")
        print("STATE " + line)
        m.log(f"LIFE.P1-run{st['runs']}", status == "COMPLETED", line)
        save(st)
        for bp, cond in (("7d-full", b["7d"] >= 5),
                         ("30d-full", b["30d"] >= 10),
                         ("100d-full", b["100d"] >= 30)):
            if cond and bp not in st["breakpoints"]:
                st["breakpoints"].append(bp)
                save(st)
                print(f"BREAKPOINT {bp} — pausing for codex check")
                return
        if served > 40 and latent > served:
            print(f"PHASE1 TARGET MET served={served} latent={latent}")
            m.log("LIFE.P1-target", True, f"served={served} latent={latent}")
            st["phase"] = 2
            save(st)
            return


def _wait_terminal(jid=None, max_wait=5400):
    """Wait for the newest FAQ_MAINTENANCE job to reach terminal state
    (RATE_LIMITED = alive, keeps waiting — auto-resumes by design)."""
    import sqlite3, os
    db = os.path.expanduser("~/.prelude/jobs.db")
    t0 = time.time()
    while time.time() - t0 < max_wait:
        conn = sqlite3.connect(db)
        row = conn.execute(
            "SELECT job_id, status FROM jobs WHERE job_type='FAQ_MAINTENANCE'"
            " ORDER BY created_at DESC LIMIT 1").fetchone()
        conn.close()
        if row and row[1] in ("COMPLETED", "FAILED", "CANCELLED"):
            return row[1]
        time.sleep(20)
    return "TIMEOUT"


SYNTH_TOPICS = ["legacy VLAN mapping matrix", "deprecated CLI flag %d",
                "historic upgrade path %d", "archived integration %d",
                "retired dashboard widget %d", "old portal theme %d"]


def p2inject():
    """Phase 2 injection: synthetic served clusters + pages up to 100."""
    import hashlib, sqlite3
    m.RK, m.BRANCH = RK, "main"   # BEFORE wiki_dir() — it reads m.RK
    _wait_terminal()
    st = led()
    cs = m.http("GET", f"{m.BACKEND}/api/faq/{RK}")[1]["clusters"]
    served = sum(1 for c in cs if c["status"] == "served")
    need = 100 - served
    wiki = m.wiki_dir()
    pd = os.path.join(wiki, "modules", "prelude-faq", "pages")
    os.makedirs(pd, exist_ok=True)
    db = os.path.expanduser("~/.prelude/faq.db")
    conn = sqlite3.connect(db)
    now = datetime.now(timezone.utc).isoformat()
    injected = []
    for i in range(need):
        slug = f"synthetic-legacy-{i:03d}"
        canonical = (SYNTH_TOPICS[i % len(SYNTH_TOPICS)] % i
                     if "%d" in SYNTH_TOPICS[i % len(SYNTH_TOPICS)]
                     else SYNTH_TOPICS[i % len(SYNTH_TOPICS)]) + "?"
        body = (f"# {canonical}\n\n[SYNTHETIC phase-2 filler] Legacy answer "
                f"body #{i}. Verified against source at deadbeef.\n")
        with open(os.path.join(pd, f"{slug}.md"), "w") as f:
            f.write(body)
        h = hashlib.sha256(body.encode()).hexdigest()
        cid = f"synth{i:03d}-{slug}"
        conn.execute(
            "INSERT OR IGNORE INTO clusters (id, repo_key, slug, canonical,"
            " status, freshness, page_content_hash, page_written_at,"
            " first_seen, last_seen, created_at, updated_at)"
            " VALUES (?,?,?,?,'served',0.5,?,?,?,?,?,?)",
            (cid, RK, slug, canonical, h, now, now, now, now, now))
        injected.append(slug)
    conn.commit(); conn.close()
    st["p2_injected"] = injected
    st["p2_used"] = 0
    st["p2_replaced"] = []
    st["p2_checks"] = []
    save(st)
    jid, status = m.run_maintenance(max_wait=3600)
    cs = m.http("GET", f"{m.BACKEND}/api/faq/{RK}")[1]["clusters"]
    served = sum(1 for c in cs if c["status"] == "served")
    idx = m.read_page("index") or ""
    m.RK, m.BRANCH = RK, "main"
    m.log("LIFE.P2-inject", served >= 99,
          f"injected={len(injected)} → served={served}; index lists "
          f"{idx.count('synthetic-legacy')} synthetics")


def p2turn():
    """Phase 2 turnover loop: hot questions evict synthetics; pause for a
    codex spot-check every 2 replacements until >=10."""
    m.RK, m.BRANCH = RK, "main"
    qs = [q.strip() for q in open("docs/FAQ_LIFE_QUESTIONS_P2.txt")
          if q.strip()]
    st = led()
    while True:
        batch = qs[st["p2_used"]:st["p2_used"] + 5]
        if not batch:
            m.log("LIFE.P2-bank-exhausted", False, str(st["p2_used"]))
            return
        for i, q in enumerate(batch):   # all hot: 4 users each
            for u in range(4):
                ask(q, f"p2-{st['p2_used']+i}-{u}", f"p2user{u}")
        st["p2_used"] += len(batch)
        save(st)
        jid, status = m.run_maintenance(max_wait=5400)
        if status != "COMPLETED":
            status = _wait_terminal()
        cs = m.http("GET", f"{m.BACKEND}/api/faq/{RK}")[1]["clusters"]
        by = {c["slug"]: c["status"] for c in cs}
        replaced = [s for s in st["p2_injected"]
                    if by.get(s) and by[s] != "served"]
        st["p2_replaced"] = replaced
        served = sum(1 for c in cs if c["status"] == "served")
        line = (f"p2 used={st['p2_used']} served={served} "
                f"replaced={len(replaced)}")
        print("STATE " + line)
        m.log(f"LIFE.P2-turn-u{st['p2_used']}", status == "COMPLETED", line)
        save(st)
        nxt = (len(st["p2_checks"]) + 1) * 2
        if len(replaced) >= 10:
            m.log("LIFE.P2-target", True, f"replaced={len(replaced)}")
            st["phase"] = 3
            save(st)
            print("PHASE2 TARGET MET")
            return
        if len(replaced) >= nxt:
            st["p2_checks"].append(len(replaced))
            save(st)
            print(f"SPOTCHECK at replaced={len(replaced)}")
            return


if __name__ == "__main__":
    {"p1": p1, "p2inject": p2inject, "p2turn": p2turn}[
        sys.argv[1] if len(sys.argv) > 1 else "p1"]()

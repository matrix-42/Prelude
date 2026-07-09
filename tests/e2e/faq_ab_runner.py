#!/usr/bin/env python3
"""LIFE Phase-3 A/B effectiveness runner (design: docs/FAQ_LIFE_P3_DESIGN.md).

Arm A: full skill package (FAQ fast path present).
Arm B: identical copy with pages/prelude-faq/ REMOVED (feature hidden).
Both arms run inside the REAL target clone (so source verification works),
same model, same read-only tools, alternating A/B order per question.

Metrics per run (JSON rows in docs/FAQ_LIFE_P3_RESULTS.json):
  files_read (from the agent's mandatory end-of-answer file list),
  wall_seconds, answer_has_citation (file:line present), faq_hit (A only),
  answer_text tail for spot audits. Honest: failures/timeouts recorded as-is.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

RK = os.environ["PRELUDE_E2E_REPO_KEY"]          # e.g. github__owner__repo__b-<16hex>__en
CLONE = os.path.expanduser(os.environ["PRELUDE_E2E_CLONE"])  # the target repo clone
WORK = os.path.expanduser("~/tmp/faq-ab")
OUT = "docs/FAQ_LIFE_P3_RESULTS.json"
PROMPT = (
    "You have the prelude skill at {skill}, ALREADY SET UP AND SYNCED — do "
    "NOT run any shell commands or setup steps (you have no Bash tool). "
    "Read {skill}/SKILL.md and follow its READ ORDER only: consult the "
    "skill's local pages via the Read tool exactly as the procedure "
    "prescribes, then verify against the repository source you are in. "
    "Answer this question about the repository:\n\n  {q}\n\nEnd your answer "
    "with a line 'FILES-READ:' followed by every file you actually read, "
    "in order, one per line."
)


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def setup_arms():
    os.makedirs(WORK, exist_ok=True)
    a = os.path.join(WORK, "armA")
    if not os.path.isdir(a):
        os.makedirs(a)
        r = sh(["curl", "-s",
                f"http://localhost:3000/api/wiki/skill-package/{RK}"
                f"?server_url=http://localhost:3000",
                "-o", f"{a}/skill.zip"])
        sh(["unzip", "-q", "skill.zip"], cwd=a)
        r = sh(["bash", "prelude/scripts/prelude.sh", "sync"], cwd=a)
        print("armA sync:", r.stdout.strip()[-120:] or r.stderr.strip()[-120:])
    b = os.path.join(WORK, "armB")
    if os.path.isdir(b):
        shutil.rmtree(b)
    shutil.copytree(a, b)
    faqdir = os.path.join(b, "prelude", "pages", "prelude-faq")
    if os.path.isdir(faqdir):
        shutil.rmtree(faqdir)          # the ONLY difference between arms
    return a, b


def questions():
    """5 total (user decision 2026-07-05: '5 个题就可以了'):
    3 covered (real served canonicals, non-synthetic) + 2 uncovered."""
    import urllib.request
    d = json.load(urllib.request.urlopen(
        f"http://localhost:8001/api/faq/{RK}"))
    covered = [c["canonical"] for c in d["clusters"]
               if c["status"] == "served"
               and not c["slug"].startswith("synthetic-")][:3]
    uncovered = [
        "How are database backup rotations scheduled and pruned?",
        "启动脚本里内存参数是怎么根据机器规格自动计算的?",
    ]
    return covered, uncovered


def run_one(q, skill_dir, arm, kind):
    t0 = time.time()
    p = sh(["claude", "-p", "--model", "sonnet",
            "--allowedTools", "Read", "Grep", "Glob"],
           input=PROMPT.format(skill=skill_dir + "/prelude", q=q),
           cwd=CLONE, timeout=600,
           env={k: v for k, v in os.environ.items()
                if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID")})
    wall = round(time.time() - t0, 1)
    out = p.stdout or ""
    files = []
    if "FILES-READ:" in out:
        files = [ln.strip() for ln in
                 out.split("FILES-READ:")[-1].strip().splitlines()
                 if ln.strip() and not ln.startswith("(")]
    return {
        "arm": arm, "kind": kind, "q": q, "wall_seconds": wall,
        "files_read": len(files), "files": files[:20],
        "faq_hit": any("prelude-faq" in f for f in files),
        "answer_has_citation": bool(
            re.search(r"[A-Za-z0-9_\-/]+\.\w{1,6}:\d+", out)),
        "rc": p.returncode, "answer_tail": out[-500:],
    }


def main():
    a, b = setup_arms()
    covered, uncovered = questions()
    rows = json.load(open(OUT)) if os.path.exists(OUT) else []
    done = {(r["arm"], r["q"]) for r in rows}
    plan = [(q, "covered") for q in covered] + \
           [(q, "uncovered") for q in uncovered]
    for i, (q, kind) in enumerate(plan):
        arms = [("A", a), ("B", b)] if i % 2 == 0 else [("B", b), ("A", a)]
        for arm, d in arms:
            if (arm, q) in done:
                continue
            row = run_one(q, d, arm, kind)
            rows.append(row)
            json.dump(rows, open(OUT, "w"), indent=1, ensure_ascii=False)
            print(f"[{arm}/{kind}] files={row['files_read']} "
                  f"wall={row['wall_seconds']}s faq_hit={row['faq_hit']} "
                  f"cite={row['answer_has_citation']} :: {q[:50]}")
    # summary
    import statistics as st
    for kind in ("covered", "uncovered"):
        for arm in ("A", "B"):
            sel = [r for r in rows if r["arm"] == arm and r["kind"] == kind
                   and r["rc"] == 0]
            if sel:
                print(f"SUMMARY {kind}/{arm}: n={len(sel)} "
                      f"files median={st.median([r['files_read'] for r in sel])} "
                      f"wall median={st.median([r['wall_seconds'] for r in sel])} "
                      f"cite rate={sum(r['answer_has_citation'] for r in sel)}/{len(sel)}")


if __name__ == "__main__":
    main()

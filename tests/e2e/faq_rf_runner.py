#!/usr/bin/env python3
"""REINFORCE runner (docs/FAQ_REINFORCE_PLAN.md v1.1) — R1/R2/R3.

Modes:
  sweep  — arm-A-only compliance sweep over the FROZEN bank (n=20).
           Compliance := prelude-faq/index.md is read BEFORE any
           pages/<module>/ file (credits both the SKILL.md 3a path and the
           atlas banner path — "FAQ consulted before walking modules").
  ab     — paired A/B, 10 covered + 5 uncovered × 2 arms, randomized arm
           order per question, answers saved for judging.
  judge  — R3: per-question paired BLIND judge (answers anonymized X/Y in
           random order; real source excerpts for every citation at a fixed
           commit; entailment + unsupported-claims + contradiction).

Metrics fixes vs the P3 runner (codex): faq_hit counts SUCCESSFUL reads only
(file must exist in that arm); paired per-question diffs + bootstrap CI.
"""
import json
import os
import random
import re
import shutil
import subprocess
import sys
import time
import uuid

RK = os.environ["PRELUDE_E2E_REPO_KEY"]          # e.g. github__owner__repo__b-<16hex>__en
CLONE = os.path.expanduser(os.environ["PRELUDE_E2E_CLONE"])  # the target repo clone
WORK = os.path.expanduser("~/tmp/faq-rf")
BANK = "docs/FAQ_RF_BANK.json"
SWEEP_OUT = "docs/FAQ_RF_SWEEP.json"
AB_OUT = "docs/FAQ_RF_AB.json"
JUDGE_OUT = "docs/FAQ_RF_JUDGE.json"
rng = random.Random(20260705)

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


def setup_arms(force=False):
    os.makedirs(WORK, exist_ok=True)
    a = os.path.join(WORK, "armA")
    if force and os.path.isdir(a):
        shutil.rmtree(a)
    if not os.path.isdir(a):
        os.makedirs(a)
        sh(["curl", "-s",
            f"http://localhost:3000/api/wiki/skill-package/{RK}"
            f"?server_url=http://localhost:3000", "-o", f"{a}/skill.zip"])
        sh(["unzip", "-q", "skill.zip"], cwd=a)
        r = sh(["bash", "prelude/scripts/prelude.sh", "sync"], cwd=a)
        print("armA sync:", (r.stderr or r.stdout).strip()[-100:])
        banner = open(os.path.join(
            a, "prelude", "pages", "index.md")).read(200)
        assert "prelude-faq-first" in banner, "banner missing after sync!"
    b = os.path.join(WORK, "armB")
    if os.path.isdir(b):
        shutil.rmtree(b)
    shutil.copytree(a, b)
    faqdir = os.path.join(b, "prelude", "pages", "prelude-faq")
    if os.path.isdir(faqdir):
        shutil.rmtree(faqdir)
    # Arm B must not carry a dangling banner pointing at a removed dir.
    idx = os.path.join(b, "prelude", "pages", "index.md")
    body = open(idx).read()
    body = re.sub(r"<!-- prelude-faq-first -->.*?<!-- /prelude-faq-first -->\n*",
                  "", body, flags=re.DOTALL)
    open(idx, "w").write(body)
    return a, b


def run_agent(q, arm_dir, arm):
    t0 = time.time()
    p = sh(["claude", "-p", "--model", "sonnet",
            "--allowedTools", "Read", "Grep", "Glob"],
           input=PROMPT.format(skill=arm_dir + "/prelude", q=q),
           cwd=CLONE, timeout=720,
           env={k: v for k, v in os.environ.items()
                if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID")})
    out = p.stdout or ""
    files = []
    if "FILES-READ:" in out:
        files = [ln.strip() for ln in
                 out.split("FILES-READ:")[-1].strip().splitlines()
                 if ln.strip() and not ln.startswith("(")]
    # successful-read filter (codex): file must exist in THIS arm / clone
    real = [f for f in files if os.path.isfile(f)]
    pages_reads = [f for f in real if "/prelude/pages/" in f]
    faq_reads = [f for f in real if "/prelude-faq/" in f]
    module_reads = [f for f in pages_reads
                    if "/prelude-faq/" not in f
                    and not f.endswith("/pages/index.md")
                    and not f.endswith("architecture-overview.md")]
    compliant = bool(faq_reads) and (
        not module_reads or
        real.index(faq_reads[0]) < real.index(module_reads[0]))
    return {
        "arm": arm, "q": q, "wall_seconds": round(time.time() - t0, 1),
        "files_read": len(real), "files": real[:25],
        "faq_hit": bool(faq_reads), "compliant": compliant,
        "answer_has_citation": bool(
            re.search(r"[A-Za-z0-9_\-/]+\.\w{1,6}:\d+", out)),
        "rc": p.returncode, "answer": out[:6000],
    }


def bank():
    return json.load(open(BANK))


def _load(path):
    return json.load(open(path)) if os.path.exists(path) else []


def _save(path, rows):
    json.dump(rows, open(path, "w"), indent=1, ensure_ascii=False)


def sweep():
    a, _ = setup_arms()
    bk = bank()
    qs = [(q, "covered") for q in bk["covered"]] + \
         [(q, "uncovered") for q in bk["uncovered"]]
    rows = _load(SWEEP_OUT)
    done = {r["q"] for r in rows}
    for q, kind in qs:
        if q in done:
            continue
        r = run_agent(q, a, "A")
        r["kind"] = kind
        rows.append(r)
        _save(SWEEP_OUT, rows)
        print(f"[sweep {len(rows)}/20] compliant={r['compliant']} "
              f"hit={r['faq_hit']} files={r['files_read']} "
              f"wall={r['wall_seconds']}s :: {q[:46]}")
    ok = sum(1 for r in rows if r["compliant"])
    print(f"SWEEP COMPLIANCE: {ok}/{len(rows)}"
          f" ({100*ok//max(1,len(rows))}%) — target ≥17/20")


def ab():
    a, b = setup_arms()
    bk = bank()
    qs = [(q, "covered") for q in bk["covered"][:10]] + \
         [(q, "uncovered") for q in bk["uncovered"][:5]]
    rows = _load(AB_OUT)
    done = {(r["arm"], r["q"]) for r in rows}
    for i, (q, kind) in enumerate(qs):
        arms = [("A", a), ("B", b)]
        rng.shuffle(arms)
        for arm, d in arms:
            if (arm, q) in done:
                continue
            r = run_agent(q, d, arm)
            r["kind"] = kind
            rows.append(r)
            _save(AB_OUT, rows)
            print(f"[ab {arm}/{kind}] files={r['files_read']} "
                  f"wall={r['wall_seconds']}s hit={r['faq_hit']} :: {q[:44]}")
    _ab_summary(rows)


def _ab_summary(rows):
    import statistics as st
    byq = {}
    for r in rows:
        if r["rc"] == 0:
            byq.setdefault(r["q"], {})[r["arm"]] = r
    for kind in ("covered", "uncovered"):
        diffs = [p["A"]["wall_seconds"] - p["B"]["wall_seconds"]
                 for q, p in byq.items()
                 if "A" in p and "B" in p and p["A"]["kind"] == kind]
        if not diffs:
            continue
        boots = []
        for _ in range(2000):
            s = [rng.choice(diffs) for _ in diffs]
            boots.append(st.median(s))
        boots.sort()
        print(f"PAIRED {kind}: n={len(diffs)} median diff(A-B)="
              f"{st.median(diffs):.1f}s  bootstrap95%CI="
              f"[{boots[49]:.1f}, {boots[1949]:.1f}]  diffs={[round(d,1) for d in diffs]}")


def _head_sha():
    return sh(["git", "-C", CLONE, "rev-parse", "HEAD"]).stdout.strip()


_CITE_RE = re.compile(
    r"((?:[A-Za-z0-9_\-.]+/)+[A-Za-z0-9_\-.]+\.[A-Za-z]\w{0,7}):(\d{1,6})(?:-(\d{1,6}))?")


def _excerpt(path, s, e, sha, ctx=10):
    body = sh(["git", "-C", CLONE, "show", f"{sha}:{path}"]).stdout
    if not body:
        return "(FILE NOT FOUND AT COMMIT)"
    lines = body.splitlines()
    lo = max(0, s - 1 - ctx)
    hi = min(len(lines), (e or s) + ctx)
    return "\n".join(f"{i+1}: {lines[i]}" for i in range(lo, hi))


def judge():
    rows = _load(AB_OUT)
    sha = _head_sha()
    byq = {}
    for r in rows:
        if r["rc"] == 0:
            byq.setdefault(r["q"], {})[r["arm"]] = r
    out = _load(JUDGE_OUT)
    done = {j["q"] for j in out}
    for q, pair in byq.items():
        if q in done or "A" not in pair or "B" not in pair:
            continue
        label = ["X", "Y"]
        rng.shuffle(label)
        mapping = {label[0]: "A", label[1]: "B"}
        sections = []
        for lab in ("X", "Y"):
            ans = pair[mapping[lab]]["answer"]
            cites = _CITE_RE.findall(ans)[:8]
            exc = "\n\n".join(
                f"--- {p}:{s}{'-'+e if e else ''} ---\n"
                + _excerpt(p, int(s), int(e) if e else None, sha)
                for p, s, e in cites) or "(no parseable citations)"
            sections.append(f"## Answer {lab}\n\n{ans[:4000]}\n\n"
                            f"## Source excerpts for Answer {lab}'s "
                            f"citations (commit {sha[:10]})\n\n{exc}")
        prompt = (
            "You are a BLIND judge. Two anonymous answers (X, Y) to the same "
            "question about a codebase. For EACH answer judge: (1) addresses "
            "the question 0-2; (2) each citation: supported / unsupported / "
            "unverifiable strictly against the given source excerpts; (3) "
            "claims made WITHOUT citation support; (4) verdict correct / "
            "partially-correct / incorrect. Then: (5) do X and Y CONTRADICT "
            "each other on any factual point (list or 'none')? Output JSON "
            "only: {\"X\": {\"addresses\": n, \"citations\": [..verdicts..], "
            "\"unsupported_claims\": [..], \"verdict\": \"..\"}, \"Y\": "
            "{...}, \"contradictions\": [..]}\n\n# Question\n\n" + q
            + "\n\n" + "\n\n".join(sections))
        p = sh(["claude", "-p", "--model", "sonnet", "--allowedTools", ""],
               input=prompt, timeout=600,
               env={k: v for k, v in os.environ.items()
                    if k not in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID")})
        raw = (p.stdout or "").strip()
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        try:
            data = json.loads(m.group(0)) if m else {"parse_error": raw[:300]}
        except Exception:
            data = {"parse_error": raw[:300]}
        out.append({"q": q, "mapping": mapping, "judgment": data})
        _save(JUDGE_OUT, out)
        va = data.get(label[mapping["A"] == "Y"] if False else
                      [k for k, v in mapping.items() if v == "A"][0], {})
        print(f"[judge {len(out)}] A-verdict={va.get('verdict')} "
              f"contradictions={len(data.get('contradictions', []) or [])} "
              f":: {q[:44]}")
    # summary
    tally = {"A": {}, "B": {}}
    for j in out:
        for lab, arm in j["mapping"].items():
            v = (j["judgment"].get(lab) or {}).get("verdict", "?")
            tally[arm][v] = tally[arm].get(v, 0) + 1
    print("JUDGE SUMMARY:", json.dumps(tally))


if __name__ == "__main__":
    {"sweep": sweep, "ab": ab, "judge": judge,
     "arms": lambda: setup_arms(force=True)}[
        sys.argv[1] if len(sys.argv) > 1 else "sweep"]()

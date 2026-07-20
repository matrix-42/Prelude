"""Aggregate cell records into per-study-type reports.

Dispatch: ANALYZERS maps study_type -> (summarize, render). The activation
analyzer is implemented; other types raise NotImplementedError LOUDLY (never
an empty or activation-shaped report for the wrong type). Old manifests
without study_type dispatch via phase -> activation.
"""
from __future__ import annotations

import glob
import json
import os
import statistics
from collections import defaultdict
from typing import Any


def load_records(run_dir: str) -> list[dict]:
    recs = []
    # legacy skill-arm layout: cells/<qid>/r<rep>/ ; other arms one deeper:
    # cells/<qid>/arm-<arm>/r<rep>/
    pats = (os.path.join(run_dir, "cells", "*", "*", "record.json"),
            os.path.join(run_dir, "cells", "*", "arm-*", "*", "record.json"))
    seen = set()
    for pat in pats:
        for p in sorted(glob.glob(pat)):
            if p in seen:
                continue
            seen.add(p)
            try:
                with open(p) as f:
                    recs.append(json.load(f))
            except Exception:  # noqa: BLE001
                continue
    return recs


def _rate(hits: int, total: int) -> str:
    return f"{hits}/{total}" + (f" = {100*hits/total:.0f}%" if total else "")


def activation_report(run_dir: str) -> dict[str, Any]:
    all_recs = load_records(run_dir)
    recs = [r for r in all_recs if r.get("status") == "ok"]
    bad = [r for r in all_recs if r.get("status") != "ok"]

    # CR-007: denominators come from the PLAN, not from surviving records.
    # Coverage reconciles EXACT cell identities (qid, rep, arm), not counts.
    planned = 0
    planned_ids: set = set()
    try:
        with open(os.path.join(run_dir, "plan.json")) as f:
            stored = json.load(f)
        planned = len(stored)
        planned_ids = {(c["qid"], c["rep"], c.get("arm", "skill")) for c in stored}
    except Exception:  # noqa: BLE001
        pass
    have_ids = {(r["cell"]["qid"], r["cell"]["rep"], r["cell"].get("arm", "skill"))
                for r in recs if r.get("cell")}
    coverage_complete = planned > 0 and planned_ids == have_ids

    # CR-011: a broken wiki-revision bracket invalidates headline numbers.
    bracket_valid = None
    canonical = True
    try:
        with open(os.path.join(run_dir, "manifest.json")) as f:
            m = json.load(f)
        bracket_valid = m.get("bracket_valid")
        canonical = m.get("canonical", True)
    except Exception:  # noqa: BLE001
        pass

    def kind(r):
        return r["cell"]["qid"].split(":")[0]

    # A non-canonical (debug_profile) run can NEVER be a publishable headline.
    if not canonical:
        headline_status = "NON-CANONICAL (debug_profile run) — never a headline"
    elif coverage_complete and bracket_valid:
        headline_status = "VALID"
    else:
        headline_status = "PARTIAL/INVALID — do not publish"
    out: dict[str, Any] = {
        "planned": planned, "n_ok": len(recs), "n_not_ok": len(bad),
        "not_ok_breakdown": {},
        "coverage_complete": coverage_complete,
        "bracket_valid": bracket_valid,
        "canonical": canonical,
        "headline_status": headline_status,
    }
    for r in bad:
        k = r.get("status", "unknown")
        out["not_ok_breakdown"][k] = out["not_ok_breakdown"].get(k, 0) + 1

    # ---- core: activation + consultation per stratum + per question
    core = [r for r in recs if kind(r) == "core"]
    act = sum(1 for r in core if r.get("skill_invoked"))
    con = sum(1 for r in core if r.get("wiki_consulted"))
    out["core"] = {
        "activation": _rate(act, len(core)),
        "wiki_consulted": _rate(con, len(core)),
        "by_stratum": {},
        "by_question": {},
    }
    strata = defaultdict(list)
    for r in core:
        strata[r["cell"]["stratum"]].append(r)
    for s, rs in sorted(strata.items()):
        out["core"]["by_stratum"][s] = {
            "activation": _rate(sum(1 for r in rs if r.get("skill_invoked")), len(rs)),
            "wiki_consulted": _rate(sum(1 for r in rs if r.get("wiki_consulted")), len(rs)),
        }
    byq = defaultdict(list)
    for r in core:
        byq[r["cell"]["qid"]].append(r)
    for q, rs in sorted(byq.items()):
        out["core"]["by_question"][q] = {
            "act": f"{sum(1 for r in rs if r.get('skill_invoked'))}/{len(rs)}",
            "wiki": f"{sum(1 for r in rs if r.get('wiki_consulted'))}/{len(rs)}",
        }

    # ---- probes: per intent robustness
    probes = [r for r in recs if kind(r) == "probe"]
    intents = defaultdict(list)
    for r in probes:
        pid = r["cell"]["qid"].split(":")[1]
        intents[pid[:-1]].append(r)  # P1a -> P1
    out["probes"] = {"activation": _rate(
        sum(1 for r in probes if r.get("skill_invoked")), len(probes)),
        "by_intent": {}}
    for i, rs in sorted(intents.items()):
        phr = defaultdict(list)
        for r in rs:
            phr[r["cell"]["qid"].split(":")[1]].append(r)
        out["probes"]["by_intent"][i] = {
            p: f"{sum(1 for r in v if r.get('skill_invoked'))}/{len(v)}"
            for p, v in sorted(phr.items())}

    # ---- negatives: false activation
    negs = [r for r in recs if kind(r) == "neg"]
    fa = sum(1 for r in negs if r.get("skill_invoked"))
    out["negatives"] = {"false_activation": _rate(fa, len(negs))}

    # ---- efficiency (capped runs — indicative only)
    durs = sorted(r["duration_seconds"] for r in recs if r.get("duration_seconds"))
    if durs:
        out["efficiency_capped"] = {
            "median_s": round(statistics.median(durs), 1),
            "p95_s": round(durs[max(0, int(len(durs) * 0.95) - 1)], 1),
        }
    return out


def _not_implemented(kind: str):
    def _raise(*_a, **_k):
        raise NotImplementedError(
            f"analyzer for study type {kind!r} is not implemented yet — "
            "refusing to emit a wrong-shaped report (build it in analysis.py "
            "ANALYZERS before running this study type)")
    return _raise


# study_type -> (summarize(run_dir)->dict, render(run_dir, summary)->str)
ANALYZERS: dict[str, tuple] = {
    # activation entries are filled in at module bottom (functions defined below)
}


def analyze_run(run_dir: str) -> tuple[dict, str]:
    """Dispatch on the manifest's study_type (legacy manifests: phase)."""
    with open(os.path.join(run_dir, "manifest.json")) as f:
        m = json.load(f)
    stype = m.get("study_type") or m.get("phase", "activation")
    if stype not in ANALYZERS:
        _not_implemented(stype)()
    summarize, render = ANALYZERS[stype]
    summary = summarize(run_dir)
    return summary, render(run_dir, summary)


def render_markdown(run_dir: str, report: dict) -> str:
    with open(os.path.join(run_dir, "manifest.json")) as f:
        m = json.load(f)
    lines = [
        f"# Activation baseline — {m['run_id']}",
        "",
        f"**HEADLINE STATUS: {report.get('headline_status')}** "
        f"(planned {report.get('planned')}, ok {report['n_ok']}, "
        f"not-ok {report['n_not_ok']} {report.get('not_ok_breakdown')}; "
        f"bracket_valid={report.get('bracket_valid')})",
        "",
        f"- methodology: {m['methodology_version']} | phase: {m['phase']}",
        f"- model: {m['model_requested']} | harness: {m['harness_git_sha'][:10]}"
        f"{' (dirty)' if m.get('harness_dirty') else ''}",
        f"- target repo: {m['target_repo_sha'][:10]} | skill zip: {m['skill_zip_sha256'][:12]}",
        f"- wiki revision: start={m.get('wiki_revision_at_start')} end={m.get('wiki_revision_at_end')}",
        f"- cells ok/not-ok: {report['n_ok']}/{report['n_not_ok']}",
        "",
        "## Core bank",
        f"- skill activation: **{report['core']['activation']}**",
        f"- wiki consulted:  **{report['core']['wiki_consulted']}**",
        "",
        "| stratum | activation | wiki consulted |",
        "|---|---|---|",
    ]
    for s, v in report["core"]["by_stratum"].items():
        lines.append(f"| {s} | {v['activation']} | {v['wiki_consulted']} |")
    lines += ["", "| question | act | wiki |", "|---|---|---|"]
    for q, v in report["core"]["by_question"].items():
        lines.append(f"| {q} | {v['act']} | {v['wiki']} |")
    lines += ["", "## Paraphrase probes",
              f"- overall activation: **{report['probes']['activation']}**", "",
              "| intent | per-phrasing activation |", "|---|---|"]
    for i, v in report["probes"]["by_intent"].items():
        lines.append(f"| {i} | " + "  ".join(f"{p}:{r}" for p, r in v.items()) + " |")
    lines += ["", "## Negatives (guardrail)",
              f"- false activation: **{report['negatives']['false_activation']}**"]
    if "efficiency_capped" in report:
        e = report["efficiency_capped"]
        lines += ["", f"## Efficiency (capped runs, indicative)",
                  f"- median {e['median_s']}s · p95 {e['p95_s']}s"]
    lines += ["", "_Capped activation runs; no answer-quality claims in this phase._"]
    return "\n".join(lines) + "\n"




# ---------------------------------------------------------------------------
# Effectiveness analyzer (Phase-2): ROUTED_observed to target + over-routing
# on controls + answer capture. Judging joins in later via judgments/.
# ---------------------------------------------------------------------------

_SYN_BASES = ("architecture-overview", "api-reference",
              "data-aggregation-patterns", "business-flows")


def _is_module_synthesis(rel: str) -> bool:
    rel = rel[:-3] if rel.endswith(".md") else rel
    return "/" in rel and rel.split("/")[-1] in _SYN_BASES \
        and not rel.startswith("prelude-faq")


def effectiveness_report(run_dir: str) -> dict[str, Any]:
    recs = load_records(run_dir)
    ok = [r for r in recs if r.get("status") == "ok"]
    canonical = True
    try:
        with open(os.path.join(run_dir, "manifest.json")) as f:
            canonical = json.load(f).get("canonical", True)
    except Exception:  # noqa: BLE001
        pass
    out: dict[str, Any] = {"n_ok": len(ok), "n_not_ok": len(recs) - len(ok),
                           "canonical": canonical,
                           "positives": {}, "controls": {}, "summary": {}}
    routed = routed_tot = over = ctrl_tot = 0
    for r in ok:
        cell = r.get("cell", {})
        meta = cell.get("meta", {})
        qid, rep = cell.get("qid"), cell.get("rep")
        obs = [p[:-3] if p.endswith(".md") else p
               for p in r.get("wiki_pages_read_observed", [])]
        key = f"{qid}/r{rep}"
        if meta.get("label") == "synthesis_required":
            tgt = meta.get("target_page")
            hit = tgt in obs
            routed_tot += 1
            routed += 1 if hit else 0
            out["positives"][key] = {
                "target": tgt, "routed_observed": hit,
                "observed": obs, "answer_chars": r.get("answer_chars"),
                "subtype": r.get("result_subtype"),
                "duration_s": r.get("duration_seconds")}
        elif meta.get("label") == "routing_control":
            extra = [p for p in obs if _is_module_synthesis(p)]
            ctrl_tot += 1
            over += 1 if extra else 0
            out["controls"][key] = {
                "over_routing": extra, "observed": obs,
                "subtype": r.get("result_subtype")}
    out["summary"] = {
        "routed_observed": f"{routed}/{routed_tot}",
        "control_over_routing": f"{over}/{ctrl_tot}",
    }
    return out


def render_effectiveness(run_dir: str, rep: dict) -> str:
    lines = [f"# Effectiveness report — {os.path.basename(run_dir)}", ""]
    if not rep.get("canonical", True):
        lines += ["> **NON-CANONICAL (debug_profile run)** — never a publishable headline.", ""]
    lines += [f"- ok cells: {rep['n_ok']} (not-ok {rep['n_not_ok']})",
              f"- ROUTED_observed (positives): **{rep['summary']['routed_observed']}**",
              f"- control over-routing: **{rep['summary']['control_over_routing']}**",
              "", "## Positives", "| cell | target | routed | subtype |", "|---|---|---|---|"]
    for k, v in sorted(rep["positives"].items()):
        lines.append(f"| {k} | {v['target']} | {'YES' if v['routed_observed'] else 'no'} | {v['subtype']} |")
    lines += ["", "## Controls (should NOT read module synthesis pages)",
              "| cell | over-routing | subtype |", "|---|---|---|"]
    for k, v in sorted(rep["controls"].items()):
        lines.append(f"| {k} | {v['over_routing'] or '-'} | {v['subtype']} |")
    lines += ["", "_ROUTED_observed = target page content actually read (prereg). "
              "Judging (ANSWER_OK) joins in via judgments/._"]
    return "\n".join(lines) + "\n"


def _src_reads(r: dict) -> int:
    # only SUCCESSFUL reads count as work — a failed source_read (ok=False) is not a read.
    return sum(1 for e in r.get("events", [])
               if e.get("kind") == "source_read" and e.get("ok", True))


def differential_report(run_dir: str) -> dict[str, Any]:
    """Mechanical/efficiency report: the SAME questions across arms (skill vs
    noskill). Answer quality (ANSWER_OK) is NOT decided here — it is the external
    dual-judge layer (judgments/). This report quantifies the efficiency delta:
    does the wiki arm read fewer source files / finish faster?"""
    all_recs = load_records(run_dir)
    recs = [r for r in all_recs if r.get("status") == "ok"]

    def _avg(xs):
        xs = [x for x in xs if x is not None]
        return round(sum(xs) / len(xs), 1) if xs else None

    by_arm: dict[str, list] = {}
    per_q: dict[str, dict] = {}
    for r in recs:
        a = r["cell"].get("arm", "skill")
        by_arm.setdefault(a, []).append(r)
        per_q.setdefault(r["cell"]["qid"], {}).setdefault(a, []).append(r)

    # differential's canonical arms are skill + noskill — show BOTH even at n=0
    # (an empty arm must stay visible and must invalidate the paired delta).
    arms = sorted(set(by_arm) | {"skill", "noskill"})
    agg = {a: {"n": len(by_arm.get(a, [])),
               "src_reads": _avg([_src_reads(r) for r in by_arm.get(a, [])]),
               "duration_s": _avg([r.get("duration_seconds") for r in by_arm.get(a, [])]),
               "wiki_pages": _avg([len(r.get("wiki_pages_read_observed", [])) for r in by_arm.get(a, [])]),
               "answer_chars": _avg([r.get("answer_chars") for r in by_arm.get(a, [])])}
           for a in arms}

    # PAIRED delta: only over (qid, rep) present in BOTH arms — comparing each arm's
    # independent mean would bias the delta whenever coverage is unequal.
    delta = None
    if by_arm.get("skill") and by_arm.get("noskill"):
        def _idx(rs):
            return {(r["cell"]["qid"], r["cell"]["rep"]): r for r in rs}
        si, ni = _idx(by_arm["skill"]), _idx(by_arm["noskill"])
        paired = sorted(set(si) & set(ni))
        unpaired = sorted(set(si) ^ set(ni))
        def _pct(a, b):
            return None if not b else round(100 * (a - b) / b)
        if paired:
            delta = {"n_pairs": len(paired), "unpaired": unpaired,
                     "src_reads_pct": _pct(_avg([_src_reads(si[k]) for k in paired]),
                                           _avg([_src_reads(ni[k]) for k in paired])),
                     "duration_pct": _pct(_avg([si[k].get("duration_seconds") for k in paired]),
                                          _avg([ni[k].get("duration_seconds") for k in paired]))}
        else:
            delta = {"n_pairs": 0, "unpaired": unpaired,
                     "note": "no paired cells — delta invalid"}

    planned = 0
    try:
        with open(os.path.join(run_dir, "plan.json")) as f:
            planned = len(json.load(f))
    except Exception:  # noqa: BLE001
        pass
    canonical = True
    try:
        with open(os.path.join(run_dir, "manifest.json")) as f:
            canonical = json.load(f).get("canonical", True)
    except Exception:  # noqa: BLE001
        pass

    per_question = {q: {a: {"src": _avg([_src_reads(r) for r in rs]),
                            "dur": _avg([r.get("duration_seconds") for r in rs]),
                            "wiki": _avg([len(r.get("wiki_pages_read_observed", [])) for r in rs])}
                        for a, rs in am.items()}
                    for q, am in per_q.items()}
    return {"n_ok": len(recs), "n_records": len(all_recs), "planned": planned,
            "canonical": canonical, "arms": arms, "by_arm": agg, "delta": delta,
            "per_question": per_question,
            "note": "efficiency/mechanical only; ANSWER_OK is the external dual-judge layer"}


def render_differential(run_dir: str, rep: dict) -> str:
    lines = [f"# Differential report — {os.path.basename(run_dir)}", ""]
    if not rep["canonical"]:
        lines += ["> **NON-CANONICAL (debug_profile run)** — efficiency signal only, "
                  "never a publishable headline.", ""]
    lines += [f"- ok cells: {rep['n_ok']} / planned {rep['planned']}",
              f"- arms: {', '.join(rep['arms'])}", "",
              "## Per-arm aggregate (efficiency)",
              "| arm | n | src reads | wall s | wiki pages | ans chars |",
              "|---|---|---|---|---|---|"]
    for a in rep["arms"]:
        v = rep["by_arm"][a]
        lines.append(f"| {a} | {v['n']} | {v['src_reads']} | {v['duration_s']} | "
                     f"{v['wiki_pages']} | {v['answer_chars']} |")
    if rep["delta"]:
        d = rep["delta"]
        if d.get("n_pairs"):
            line = (f"**skill vs no-skill (paired, n={d['n_pairs']}):** source reads "
                    f"**{d['src_reads_pct']}%**, wall-time **{d['duration_pct']}%** "
                    "(negative = skill arm cheaper).")
            if d.get("unpaired"):
                line += f" ⚠️ {len(d['unpaired'])} unpaired cell(s) excluded from the delta."
            lines += ["", line]
        else:
            lines += ["", f"**delta invalid** — {d.get('note', 'no paired cells')} "
                      f"(unpaired: {d.get('unpaired')})."]
    lines += ["", "## Per-question (avg over reps)", "| qid | arm | src | wall s | wiki |",
              "|---|---|---|---|---|"]
    for q in sorted(rep["per_question"]):
        for a in sorted(rep["per_question"][q]):
            v = rep["per_question"][q][a]
            lines.append(f"| {q} | {a} | {v['src']} | {v['dur']} | {v['wiki']} |")
    lines += ["", "_Mechanical/efficiency only. Answer quality (ANSWER_OK) and the "
              "value verdict come from the external dual-judge layer (judgments/), not this report._"]
    return "\n".join(lines) + "\n"


# register implemented analyzers (functions defined above)
ANALYZERS["activation"] = (activation_report, render_markdown)
ANALYZERS["diversity"] = (activation_report, render_markdown)  # same shape: activation metrics over a phrasing bank
ANALYZERS["effectiveness"] = (effectiveness_report, render_effectiveness)
ANALYZERS["differential"] = (differential_report, render_differential)

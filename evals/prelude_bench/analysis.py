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


def _publishable(m: dict) -> tuple[bool, list]:
    """Is this run's number trustworthy enough to quote as a headline result?

    We TRUST the manifest our own runner wrote: at run time it already knows whether the
    run was canonical (not a debug profile), full-tier (not a smoke subset), un-limited,
    source-aligned and on a clean tree, and it records that verdict in `publishable` /
    `publishable_reasons` (including a resume that downgraded to dirty/drifted). So the
    stored verdict is the source of truth. Older manifests without the field fall back to
    a couple of provenance checks.
    """
    if "publishable" in m:
        return bool(m.get("publishable")), list(m.get("publishable_reasons", []))
    reasons: list = []
    if not m.get("canonical", True):
        reasons.append("debug run")
    if m.get("harness_dirty"):
        reasons.append("harness tree dirty")
    sa = m.get("source_alignment") or {}
    if not sa.get("source_aligned", True):
        reasons.append("source not aligned to the wiki commit")
    return (not reasons), reasons


def _gate_publishable(run_dir: str, publishable: bool, reasons: list,
                      bracket_valid) -> tuple[bool, list]:
    """Add the two facts only known at analysis time to the manifest's stored verdict:
    the run must be COMPLETE (every planned cell has an ok record) and the wiki revision
    must not have changed mid-run. Everything else (tier / limit / canonical / dirty /
    drift / resume) is already reflected in the manifest verdict `_publishable` trusts."""
    reasons = list(reasons)
    if bracket_valid is not True:
        publishable = False
        reasons.append("wiki revision changed during the run")
    try:
        with open(os.path.join(run_dir, "plan.json")) as f:
            planned = {(c["qid"], c["rep"], c.get("arm", "skill")) for c in json.load(f)}
    except Exception:  # noqa: BLE001
        planned = set()
    recs = load_records(run_dir)
    ok = [r for r in recs if r.get("status") == "ok"]
    have = {(r["cell"]["qid"], r["cell"]["rep"], r["cell"].get("arm", "skill"))
            for r in ok if r.get("cell")}
    if not planned or planned != have:
        publishable = False
        reasons.append("run incomplete (not every planned cell completed)")
    if len(recs) != len(ok):
        publishable = False
        reasons.append("some cells did not complete OK")
    return publishable, reasons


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
    publishable = None
    pub_reasons: list = []
    m: dict = {}
    try:
        with open(os.path.join(run_dir, "manifest.json")) as f:
            m = json.load(f)
        bracket_valid = m.get("bracket_valid")
        canonical = m.get("canonical", True)
        publishable, pub_reasons = _publishable(m)   # legacy: re-derived, not just canonical
    except Exception:  # noqa: BLE001
        pass

    def kind(r):
        return r["cell"]["qid"].split(":")[0]

    # ALL analyzers publish through the SAME gate: static publishability (canonical +
    # aligned + clean harness + full tier + no --limit) AND complete coverage-by-identity
    # AND zero not-ok AND bracket IS True.
    tier = m.get("tier", "full") if isinstance(m, dict) else "full"
    publishable, pub_reasons = _gate_publishable(run_dir, publishable, pub_reasons, bracket_valid)
    if publishable:
        headline_status = "VALID"
    else:
        headline_status = f"NON-PUBLISHABLE [{tier}] ({', '.join(pub_reasons) or 'see manifest'}) — not a headline"
    out: dict[str, Any] = {
        "planned": planned, "n_ok": len(recs), "n_not_ok": len(bad),
        "not_ok_breakdown": {},
        "coverage_complete": coverage_complete,
        "bracket_valid": bracket_valid,
        "canonical": canonical,
        "publishable": publishable,
        "publishable_reasons": pub_reasons,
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

    # ---- generic bank fallback: a flat `questions:` bank has no core/probe/neg kinds,
    # so aggregate by cell.expect_activation (positives = should activate; negatives = not).
    generic = [r for r in recs if kind(r) not in ("core", "probe", "neg", "diag")]
    if generic:
        pos = [r for r in generic if r["cell"].get("expect_activation", True)]
        neg2 = [r for r in generic if not r["cell"].get("expect_activation", True)]
        byq: dict[str, list] = defaultdict(list)
        for r in generic:
            byq[r["cell"]["qid"]].append(r)
        out["generic"] = {
            "activation_positives": _rate(sum(1 for r in pos if r.get("skill_invoked")), len(pos)),
            "false_activation_negatives": _rate(sum(1 for r in neg2 if r.get("skill_invoked")), len(neg2)),
            "by_question": {q: f"{sum(1 for r in rs if r.get('skill_invoked'))}/{len(rs)}"
                            for q, rs in sorted(byq.items())},
        }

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
    def g(k, default="?"):        # tolerant: legacy/ad-hoc manifests may omit fields
        v = m.get(k)
        return default if v is None else v
    lines = [
        f"# Activation report — {g('run_id', os.path.basename(run_dir))}",
        "",
        f"**HEADLINE STATUS: {report.get('headline_status')}** "
        f"(planned {report.get('planned')}, ok {report['n_ok']}, "
        f"not-ok {report['n_not_ok']} {report.get('not_ok_breakdown')}; "
        f"bracket_valid={report.get('bracket_valid')})",
        "",
        f"- methodology: {g('methodology_version')} | type: {g('study_type', g('phase'))}",
        f"- model: {g('model_requested')} | harness: {str(g('harness_git_sha',''))[:10]}"
        f"{' (dirty)' if m.get('harness_dirty') else ''}",
        f"- target repo: {str(g('target_repo_sha',''))[:10]} | skill zip: {str(g('skill_zip_sha256',''))[:12]}",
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
    if "generic" in report:
        g = report["generic"]
        lines += ["", "## Activation (generic bank, by expect_activation)",
                  f"- positives activated: **{g['activation_positives']}**",
                  f"- false activation (negatives): **{g['false_activation_negatives']}**",
                  "", "| question | activated |", "|---|---|"]
        lines += [f"| {q} | {v} |" for q, v in g["by_question"].items()]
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
    publishable, pub_reasons, bracket_valid = True, [], None
    try:
        with open(os.path.join(run_dir, "manifest.json")) as f:
            _m = json.load(f)
        publishable, pub_reasons = _publishable(_m)
        bracket_valid = _m.get("bracket_valid")
    except Exception:  # noqa: BLE001
        pass
    publishable, pub_reasons = _gate_publishable(run_dir, publishable, pub_reasons, bracket_valid)
    out: dict[str, Any] = {"n_ok": len(ok), "n_not_ok": len(recs) - len(ok),
                           "publishable": publishable, "publishable_reasons": pub_reasons,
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
    if not rep.get("publishable", True):
        lines += [f"> **NON-PUBLISHABLE** ({', '.join(rep.get('publishable_reasons') or []) or 'see manifest'}) "
                  "— never a headline.", ""]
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
    else:
        # An ENTIRE arm is absent (e.g. an orphaned/pre-fix skill-only plan). Never
        # leave delta null — emit an explicit invalid delta naming the missing arm and
        # the orphan identities, so the report can never read as "no difference".
        missing = [a for a in ("skill", "noskill") if not by_arm.get(a)]
        present = {(r["cell"]["qid"], r["cell"]["rep"])
                   for a in ("skill", "noskill") for r in by_arm.get(a, [])}
        delta = {"n_pairs": 0, "unpaired": sorted(present),
                 "note": f"arm(s) wholly absent: {missing} — delta invalid (orphaned pair)"}

    planned = 0
    try:
        with open(os.path.join(run_dir, "plan.json")) as f:
            planned = len(json.load(f))
    except Exception:  # noqa: BLE001
        pass
    publishable, pub_reasons, bracket_valid = True, [], None
    try:
        with open(os.path.join(run_dir, "manifest.json")) as f:
            _m = json.load(f)
        publishable, pub_reasons = _publishable(_m)
        bracket_valid = _m.get("bracket_valid")
    except Exception:  # noqa: BLE001
        pass
    publishable, pub_reasons = _gate_publishable(run_dir, publishable, pub_reasons, bracket_valid)

    per_question = {q: {a: {"src": _avg([_src_reads(r) for r in rs]),
                            "dur": _avg([r.get("duration_seconds") for r in rs]),
                            "wiki": _avg([len(r.get("wiki_pages_read_observed", [])) for r in rs])}
                        for a, rs in am.items()}
                    for q, am in per_q.items()}
    return {"n_ok": len(recs), "n_records": len(all_recs), "planned": planned,
            "publishable": publishable, "publishable_reasons": pub_reasons,
            "arms": arms, "by_arm": agg, "delta": delta,
            "per_question": per_question,
            "note": "efficiency/mechanical only; ANSWER_OK is the external dual-judge layer"}


def render_differential(run_dir: str, rep: dict) -> str:
    lines = [f"# Differential report — {os.path.basename(run_dir)}", ""]
    if not rep.get("publishable", True):
        lines += [f"> **NON-PUBLISHABLE** ({', '.join(rep.get('publishable_reasons') or []) or 'see manifest'}) "
                  "— efficiency signal only, never a headline.", ""]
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


# ---------------------------------------------------------------------------
# Generic arm-vs-arm paired contrast (A/B wiki variants) — exp/1 plumbing.
# differential_report stays fixed to skill/noskill; this contrast takes ANY
# two arm names, pairs by (qid, rep), and quantifies uncertainty with a
# cluster bootstrap over QUESTIONS (reps stay nested in their question, so
# repetitions never masquerade as independent tasks).
# ---------------------------------------------------------------------------

def cluster_bootstrap_ci(deltas_by_qid: dict[str, list[float]],
                         n_boot: int = 10000, alpha: float = 0.10,
                         seed: int = 42) -> Optional[dict[str, Any]]:
    """Two-sided (1-alpha) percentile CI for the mean paired delta.

    Resamples QUESTIONS with replacement; a resampled question contributes
    all of its per-rep deltas. Deterministic under `seed`.
    """
    import random
    clusters = [v for v in deltas_by_qid.values() if v]
    if not clusters:
        return None
    flat_all = [d for cl in clusters for d in cl]
    if len(clusters) < 2:
        # One question cannot estimate task-population uncertainty — every
        # resample is the same cluster and the CI collapses to the mean.
        return {"mean": round(sum(flat_all) / len(flat_all), 4),
                "insufficient_clusters": len(clusters),
                "n_questions": len(clusters), "n_pairs": len(flat_all),
                "seed": seed}
    rng = random.Random(seed)
    stats: list[float] = []
    for _ in range(n_boot):
        sample = [clusters[rng.randrange(len(clusters))] for _ in clusters]
        flat = [d for cl in sample for d in cl]
        stats.append(sum(flat) / len(flat))
    stats.sort()
    lo = stats[int((alpha / 2) * n_boot)]
    hi = stats[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return {"mean": round(sum(flat_all) / len(flat_all), 4),
            "ci_lo": round(lo, 4), "ci_hi": round(hi, 4),
            "alpha": alpha, "n_boot": n_boot,
            "n_questions": len(clusters), "n_pairs": len(flat_all),
            "seed": seed}


def _metric_value(rec: dict, metric: str) -> Optional[float]:
    if metric == "src_reads":
        return float(_src_reads(rec))
    if metric == "wiki_pages":
        return float(len(rec.get("wiki_pages_read_observed", [])))
    if metric == "output_tokens":
        u = rec.get("usage") or {}
        v = u.get("output_tokens")
        return float(v) if v is not None else None
    if metric == "input_tokens_total":
        u = rec.get("usage") or {}
        parts = [u.get("input_tokens"), u.get("cache_creation_input_tokens"),
                 u.get("cache_read_input_tokens")]
        vals = [v for v in parts if v is not None]
        return float(sum(vals)) if vals else None
    v = rec.get(metric)
    return float(v) if v is not None else None


AB_METRICS = ("src_reads", "duration_seconds", "answer_chars",
              "wiki_pages", "output_tokens", "input_tokens_total")


def ab_contrast_report(run_dir: str, arm_a: str, arm_b: str,
                       metrics: tuple = AB_METRICS,
                       seed: int = 42) -> dict[str, Any]:
    """Paired contrast of two arbitrarily named arms over the SAME
    (qid, rep) cells. Deltas are B − A. Answer quality (ANSWER_OK) joins
    via the external dual-judge overlay exactly as in differential runs —
    this report carries the mechanical metrics plus per-cell pairing so the
    overlay can reuse it. Cells with source_attribution == 'partial' are
    EXCLUDED from source-level metrics only (src_reads), never from the
    others."""
    if arm_a == arm_b:
        raise ValueError(f"ab_contrast_report: identical arms {arm_a!r}")
    all_recs = load_records(run_dir)
    recs = [r for r in all_recs if r.get("status") == "ok"]
    idx: dict[str, dict] = {arm_a: {}, arm_b: {}}
    seen_all: dict[str, set] = {arm_a: set(), arm_b: set()}
    for r in all_recs:
        arm = r["cell"].get("arm")
        if arm in idx:
            seen_all[arm].add((r["cell"]["qid"], r["cell"]["rep"]))
    for r in recs:
        arm = r["cell"].get("arm")
        if arm in idx:
            idx[arm][(r["cell"]["qid"], r["cell"]["rep"])] = r
    # Coverage reconciliation against the PLAN: survivor-only analysis can
    # fabricate a clean-looking contrast when whole cells died. A missing or
    # unparseable plan leaves planned=None and coverage_complete=None
    # (unknown), never a silent pass.
    planned: dict[str, set] = {arm_a: set(), arm_b: set()}
    plan_known = False
    try:
        with open(os.path.join(run_dir, "plan.json")) as f:
            for entry in json.load(f):
                cell = entry.get("cell", entry)
                arm = cell.get("arm")
                if arm in planned and cell.get("qid") is not None:
                    planned[arm].add((cell["qid"], cell.get("rep", 0)))
                    plan_known = True
    except Exception:  # noqa: BLE001
        pass
    coverage = {}
    for arm in (arm_a, arm_b):
        cov = {"ok": len(idx[arm]),
               "not_ok": len(seen_all[arm]) - len(idx[arm])}
        if plan_known:
            cov["planned"] = len(planned[arm])
            cov["missing"] = sorted(
                list(k) for k in (planned[arm] - seen_all[arm]))
        coverage[arm] = cov
    # SET equality, not count equality: {planned q0} vs {ok q1} must read
    # as incomplete even though the counts match.
    coverage_complete = (
        all(set(idx[a]) == planned[a] for a in (arm_a, arm_b))
        if plan_known else None)
    paired = sorted(set(idx[arm_a]) & set(idx[arm_b]))
    unpaired = sorted(set(idx[arm_a]) ^ set(idx[arm_b]))
    out: dict[str, Any] = {
        "arm_a": arm_a, "arm_b": arm_b, "n_pairs": len(paired),
        "unpaired": [list(k) for k in unpaired],
        "coverage": coverage, "coverage_complete": coverage_complete,
        "metrics": {}, "seed": seed,
    }
    for metric in metrics:
        deltas_by_qid: dict[str, list[float]] = {}
        excluded_partial = 0
        excluded_unknown = 0
        for (qid, rep) in paired:
            ra, rb = idx[arm_a][(qid, rep)], idx[arm_b][(qid, rep)]
            if metric == "src_reads":
                # Source-level metrics demand EXPLICIT full attribution on
                # both sides; legacy/malformed records (no field) are
                # excluded as unknown, not treated as attributable.
                atts = (ra.get("source_attribution"),
                        rb.get("source_attribution"))
                if "partial" in atts:
                    excluded_partial += 1
                    continue
                if atts != ("full", "full"):
                    excluded_unknown += 1
                    continue
            va, vb = _metric_value(ra, metric), _metric_value(rb, metric)
            if va is None or vb is None:
                continue
            deltas_by_qid.setdefault(qid, []).append(vb - va)
        out["metrics"][metric] = {
            "ci": cluster_bootstrap_ci(deltas_by_qid, seed=seed),
            "excluded_partial_attribution": excluded_partial,
            "excluded_unknown_attribution": excluded_unknown,
        }
    # Preregistered token gate input: per-pair RELATIVE input reduction
    # (A − B)/A over input_tokens_total, cluster-bootstrapped. Zero/absent
    # baselines are skipped and counted — they cannot define a reduction.
    red_by_qid: dict[str, list[float]] = {}
    skipped_zero = 0
    for (qid, rep) in paired:
        va = _metric_value(idx[arm_a][(qid, rep)], "input_tokens_total")
        vb = _metric_value(idx[arm_b][(qid, rep)], "input_tokens_total")
        if va is None or vb is None:
            continue
        if va <= 0:
            skipped_zero += 1
            continue
        red_by_qid.setdefault(qid, []).append((va - vb) / va)
    out["input_reduction"] = {
        "ci": cluster_bootstrap_ci(red_by_qid, seed=seed),
        "skipped_zero_baseline": skipped_zero,
    }
    return out


def quality_contrast_report(run_dir: str, arm_a: str, arm_b: str,
                            seed: int = 42) -> dict[str, Any]:
    """ANSWER_OK paired contrast over dual-judge consensus values.

    Pairs (qid, rep) cells present in BOTH arms whose consensus is decided
    (both judges agree, or a reconciliation exists); disagreement cells are
    counted, never averaged in. Delta unit = PERCENTAGE POINTS (B − A), so
    the frozen ±20-pt screen reads directly off the CI.
    """
    from .judging import answer_ok_value, load_judgments
    if arm_a == arm_b:
        raise ValueError("identical arms")
    judged = load_judgments(run_dir)
    vals: dict[str, dict[tuple, float]] = {arm_a: {}, arm_b: {}}
    undecided: list[list] = []
    single_judge = 0
    for (qid, rep, arm), by_judge in judged.items():
        if arm not in vals:
            continue
        v = answer_ok_value(by_judge)
        if v is None:
            undecided.append([qid, rep, arm])
            continue
        if len(by_judge) < 2:
            single_judge += 1
        vals[arm][(qid, rep)] = v
    paired = sorted(set(vals[arm_a]) & set(vals[arm_b]))
    deltas_by_qid: dict[str, list[float]] = {}
    for (qid, rep) in paired:
        deltas_by_qid.setdefault(qid, []).append(
            (vals[arm_b][(qid, rep)] - vals[arm_a][(qid, rep)]) * 100.0)
    rates = {a: (round(100.0 * sum(vals[a].values()) / len(vals[a]), 1)
                 if vals[a] else None) for a in (arm_a, arm_b)}
    return {"arm_a": arm_a, "arm_b": arm_b,
            "n_pairs": len(paired),
            "answer_ok_rate": rates,
            "delta_pp_ci": cluster_bootstrap_ci(deltas_by_qid, seed=seed),
            "undecided_cells": undecided,
            "single_judge_cells": single_judge}

#!/usr/bin/env python3
"""Diversity activation report: per-concept, per-factor-level activation +
symmetric-negative false-activation. Reads a diversity run dir (records carry
cell.meta with concept/scope/language/register/explicit/length).

Usage: python3 evals/scripts/diversity_report.py <run_dir> [<run_dir2> ...]
(multiple dirs merged by cell identity — e.g. smoke + full).
"""
from __future__ import annotations
import glob, json, os, sys, collections


def load(run_dirs):
    seen = {}
    for rd in run_dirs:
        for p in glob.glob(os.path.join(rd, "cells", "*", "*", "record.json")):
            try:
                r = json.load(open(p))
            except Exception:  # noqa: BLE001
                continue
            if r.get("status") != "ok":
                continue
            c = r.get("cell", {})
            seen[(c.get("qid"), c.get("rep"))] = r  # later dir wins (full > smoke)
    return list(seen.values())


def _rate(rs):
    a = sum(1 for r in rs_act(rs))
    return a, len(rs)


def rs_act(rs):
    return [r for r in rs if r.get("skill_invoked")]


def report(run_dirs):
    recs = load(run_dirs)
    meta = lambda r: r.get("cell", {}).get("meta", {})
    inb = [r for r in recs if meta(r).get("scope") in ("in", "boundary")]
    out = [r for r in recs if meta(r).get("scope") == "out"]

    lines = ["# Activation Bank v2 — phrasing-diversity report", ""]
    lines.append(f"- ok records: {len(recs)} (in/boundary {len(inb)}, out-scope {len(out)})")
    fa = sum(1 for r in out if r.get("skill_invoked"))
    lines.append(f"- **symmetric-negative false-activation: {fa}/{len(out)}**"
                 + (f" = {100*fa/len(out):.0f}%" if out else ""))
    ina = sum(1 for r in inb if r.get("skill_invoked"))
    lines.append(f"- **in/boundary activation: {ina}/{len(inb)}**"
                 + (f" = {100*ina/len(inb):.0f}%" if inb else ""))

    # by concept (in/boundary only)
    lines += ["", "## By concept (in-scope + boundary)", "| concept | scope | activation |", "|---|---|---|"]
    byc = collections.defaultdict(list)
    for r in inb:
        byc[(meta(r).get("concept"), meta(r).get("scope"))].append(r)
    for (cc, sc), rs in sorted(byc.items(), key=lambda x: (x[0][1], x[0][0])):
        a = sum(1 for r in rs if r.get("skill_invoked"))
        lines.append(f"| {cc} | {sc} | {a}/{len(rs)} = {100*a/len(rs):.0f}% |")

    # by factor level (boundary only — where phrasing varies most)
    bd = [r for r in inb if meta(r).get("scope") == "boundary"]
    lines += ["", "## By phrasing factor (BOUNDARY concepts only — the discriminating set)",
              "_which factor level tanks activation?_", ""]
    for fac in ("register", "language", "explicit", "length"):
        lines += [f"### {fac}", "| level | activation |", "|---|---|"]
        byf = collections.defaultdict(list)
        for r in bd:
            byf[meta(r).get(fac)].append(r)
        for lvl, rs in sorted(byf.items(), key=lambda x: -(_rate(x[1])[0] / max(_rate(x[1])[1], 1))):
            a = sum(1 for r in rs if r.get("skill_invoked"))
            lines.append(f"| {lvl} | {a}/{len(rs)} = {100*a/len(rs):.0f}% |")
        lines.append("")

    # false-activation by out-scope concept/factor
    if out:
        lines += ["## Symmetric negatives — false activation by concept",
                  "| concept | false-activation |", "|---|---|"]
        byo = collections.defaultdict(list)
        for r in out:
            byo[meta(r).get("concept")].append(r)
        for cc, rs in sorted(byo.items()):
            a = sum(1 for r in rs if r.get("skill_invoked"))
            lines.append(f"| {cc} | {a}/{len(rs)} |")

    # activation breakers: boundary/in phrasings that did NOT activate (any rep)
    lines += ["", "## Activation breakers (in/boundary phrasings that failed to activate)",
              "| qid | concept | register | lang | explicit | act |", "|---|---|---|---|---|---|"]
    byq = collections.defaultdict(list)
    for r in inb:
        byq[r["cell"]["qid"]].append(r)
    for q, rs in sorted(byq.items()):
        a = sum(1 for r in rs if r.get("skill_invoked"))
        if a < len(rs):
            m = meta(rs[0])
            lines.append(f"| {q} | {m.get('concept')} | {m.get('register')} | "
                         f"{m.get('language')} | {m.get('explicit')} | {a}/{len(rs)} |")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(report(sys.argv[1:]))

#!/usr/bin/env python3
"""Validate the SAME effective study that run.py would execute (same CLI surface,
same overrides, same target resolution) and print the execution plan. Zero LLM.

Exit 0 = ready to run; exit 1 = problems listed.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.config import validate_study, validate_banks  # noqa: E402
from prelude_bench.cli import add_study_args, build_study  # noqa: E402
from prelude_bench.planner import build_plan, plan_summary  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    add_study_args(ap)   # same surface as run.py: --category/--study/--questions/--tier/--limit/overrides
    args = ap.parse_args()

    # resolve=True so preflight sees the SAME wiki_key/worktree run.py will use
    # (read-only: fills fields, runs nothing).
    study = build_study(args, resolve=True)
    problems = validate_study(study) + validate_banks(study)
    if problems:
        print("VALIDATION FAILED:")
        for p in problems:
            print(f"  - {p}")
        return 1

    cells = build_plan(study)
    prof = study.run_profile
    summ = plan_summary(cells)
    # "measurement-scope-eligible" = the config CHOOSES a publishable-capable scope
    # (full tier, no --limit, canonical). It is NOT a publishability verdict: the run
    # is publishable only if it ALSO ends up source-aligned + clean-harness + fully
    # covered + bracket-valid, all decided at run time (see runner.write_manifest /
    # analysis._gate_publishable). This line is zero-LLM readiness, not a result.
    scope_eligible = (study.tier == "full"
                      and study.raw.get("runs", {}).get("limit") is None
                      and study.is_canonical)
    print("VALIDATION OK (zero-LLM readiness — NOT an executed or publishable result)")
    print(f"  category: {study.study_type} | tier: {study.tier} | "
          f"limit: {study.raw.get('runs', {}).get('limit')} | "
          f"measurement-scope-eligible: {scope_eligible} "
          f"(final publishability also needs source-aligned + clean tree + full coverage at run time)")
    print(f"  run method: mode={prof['mode']} protocol={prof['protocol']} cap={prof['cap']} arms={prof['arms']}")
    print(f"  host: {study.host} (allowlisted) | worktree: {study.worktree} | wiki: {study.wiki_key}")
    print(f"  plan: {summ['data_points']} data points -> {summ['cells']} cells "
          f"(by_kind={summ['by_kind']}, capped_cells={summ['capped']})")
    print(f"  rough serial estimate: ~{summ['cells']} min at ~60s/cell")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

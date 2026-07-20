#!/usr/bin/env python3
"""Validate config + banks + environment and print the execution plan.

Zero LLM. Exit 0 = ready to run; exit 1 = problems listed.
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.config import load_study, validate_study, validate_banks  # noqa: E402
from prelude_bench.planner import build_plan, plan_summary  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--study", required=True)
    args = ap.parse_args()

    study = load_study(args.study)
    problems = validate_study(study)

    problems += validate_banks(study)

    if problems:
        print("VALIDATION FAILED:")
        for p in problems:
            print(f"  - {p}")
        return 1

    cells = build_plan(study)
    print("VALIDATION OK")
    print(f"  host: {study.host} (allowlisted)")
    print(f"  worktree: {study.worktree}")
    print(f"  wiki: {study.wiki_key}")
    print(f"  plan: {plan_summary(cells)}")
    est = len(cells) * 60
    print(f"  rough serial estimate: ~{est//60} min at ~60s/cell")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Run a study. Two entry shapes (see cli.add_study_args):

  everyday:  run.py --category {activation,effectiveness,differential} --questions FILE
  frozen:    run.py --study FILE            (advanced — a preset config, verbatim)

Target/auth auto-resolve (host default localhost; token from env/--env-file/repo
.env.local; skill zip downloaded + cached; wiki key + worktree from git + catalog).
CLI flags override local.yaml, which overrides defaults. Validates the SAME effective
study it will execute (shared with validate.py); refuses on any problem.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.config import REPO_ROOT, validate_study, validate_banks  # noqa: E402
from prelude_bench.cli import add_study_args, build_study, resolve_run_dir  # noqa: E402
from prelude_bench.runner import run_study  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    add_study_args(ap)
    ap.add_argument("--resume", help="existing run id to resume")
    args = ap.parse_args()

    study = build_study(args, resolve=True)
    problems = validate_study(study) + validate_banks(study)
    if problems:
        print("refusing to run — validation problems:")
        for p in problems:
            print(f"  - {p}")
        return 1

    runs_dir = os.path.join(REPO_ROOT, study.raw["output"]["runs_dir"])
    if args.resume:
        run_id = args.resume
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        suffix = "" if study.is_canonical else f"-debug-{study.debug_profile}"
        run_id = f"{stamp}-{study.raw['study']['id_prefix']}{suffix}"
    run_dir = resolve_run_dir(runs_dir, run_id)   # basename-only + stays under runs_dir
    print(f"run dir: {run_dir}")
    manifest = run_study(study, run_dir)
    print(f"completed: {manifest.get('completed_at')}")
    print(f"analyze with: python3 evals/scripts/analyze.py {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

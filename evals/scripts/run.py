#!/usr/bin/env python3
"""Run a study. Validates first; refuses on any validation problem."""
import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.config import REPO_ROOT, load_study, validate_study, validate_banks  # noqa: E402
from prelude_bench.runner import run_study  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--study", required=True)
    ap.add_argument("--resume", help="existing run id to resume")
    ap.add_argument("--debug-profile", dest="debug_profile", default=None,
                    help="NON-CANONICAL escape hatch (e.g. 'full'): run an "
                         "activation/diversity bank uncapped for inspection. Marks "
                         "the run non-canonical, gets a distinct fingerprint + run-id "
                         "suffix, and can never be a publishable headline.")
    args = ap.parse_args()

    study = load_study(args.study)
    if args.debug_profile:
        study.raw.setdefault("runs", {})["debug_profile"] = args.debug_profile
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
        # suffix from the RESOLVED profile (catches a config-embedded debug_profile too),
        # not just the CLI arg — a non-canonical run must always carry the debug suffix.
        suffix = "" if study.is_canonical else f"-debug-{study.debug_profile}"
        run_id = f"{stamp}-{study.raw['study']['id_prefix']}{suffix}"
    run_dir = os.path.join(runs_dir, run_id)
    print(f"run dir: {run_dir}")
    manifest = run_study(study, run_dir)
    print(f"completed: {manifest.get('completed_at')}")
    print(f"analyze with: python3 evals/scripts/analyze.py {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

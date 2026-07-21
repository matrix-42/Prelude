#!/usr/bin/env python3
"""Run a study. Two entry shapes:

  everyday:  run.py --category {activation,effectiveness,differential} --questions FILE
  frozen:    run.py --study FILE            (advanced — a preset config, verbatim)

Target/auth values auto-resolve (host default localhost, token from env/.env.local,
and — once implemented — skill zip + wiki key + worktree). CLI flags override
local.yaml, which overrides defaults. Validates first; refuses on any problem.
"""
import argparse
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.config import (  # noqa: E402
    REPO_ROOT, CATEGORY_PRESETS, load_study, validate_study, validate_banks)
from prelude_bench.runner import run_study, resolve_target  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--category", choices=sorted(CATEGORY_PRESETS),
                   help="everyday path: selects the run method + preset")
    g.add_argument("--study", help="frozen/advanced path: a preset config verbatim")
    ap.add_argument("--questions", help="questions bank file (replaces the preset's banks)")
    ap.add_argument("--host")
    ap.add_argument("--worktree")
    ap.add_argument("--wiki-key", dest="wiki_key")
    ap.add_argument("--skill-zip", dest="skill_zip")
    ap.add_argument("--env-file", dest="env_file")
    ap.add_argument("--resume", help="existing run id to resume")
    ap.add_argument("--debug-profile", dest="debug_profile", default=None,
                    help="NON-CANONICAL escape hatch (e.g. 'full'): activation bank run "
                         "uncapped; distinct fingerprint/run-id; never a publishable headline.")
    ap.add_argument("--allow-source-drift", dest="allow_source_drift", action="store_true",
                    help="continue when the worktree HEAD != the wiki's generated commit; "
                         "the run is then marked non-publishable.")
    args = ap.parse_args()

    overrides: dict = {"target": {}, "auth": {}}
    if args.host:
        overrides["target"]["host"] = args.host
    if args.worktree:
        overrides["target"]["worktree"] = os.path.abspath(args.worktree)
    if args.wiki_key:
        overrides["target"]["wiki_key"] = args.wiki_key
    if args.skill_zip:
        overrides["target"]["skill_zip"] = os.path.abspath(args.skill_zip)
    if args.env_file:
        overrides["auth"]["env_file"] = os.path.abspath(args.env_file)

    study_path = args.study or CATEGORY_PRESETS[args.category]
    study = load_study(study_path, overrides=overrides, questions=args.questions)
    if args.debug_profile:
        study.raw.setdefault("runs", {})["debug_profile"] = args.debug_profile
    if args.allow_source_drift:
        study.raw.setdefault("runs", {})["allow_source_drift"] = True

    resolve_target(study)   # fill worktree + wiki_key from git + catalog when absent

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
    run_dir = os.path.join(runs_dir, run_id)
    print(f"run dir: {run_dir}")
    manifest = run_study(study, run_dir)
    print(f"completed: {manifest.get('completed_at')}")
    print(f"analyze with: python3 evals/scripts/analyze.py {run_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Shared CLI surface for run.py + validate.py.

Both scripts build the SAME effective study through build_study(), so validate
checks exactly what run executes (same overrides, tier/limit/debug, and target
resolution). Keeping this in one place is what fixes the validate!=run drift.
"""
from __future__ import annotations

import os
import re

from .config import CATEGORY_PRESETS, load_study
from .runner import resolve_target


def add_study_args(ap) -> None:
    """Add the common study-selection + override flags to an ArgumentParser."""
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--category", choices=sorted(CATEGORY_PRESETS),
                   help="everyday path: selects the run method + preset")
    g.add_argument("--study", help="frozen/advanced path: a preset config verbatim")
    ap.add_argument("--questions", help="questions bank file (replaces the preset's banks)")
    ap.add_argument("--tier", choices=["smoke", "full", "all"],
                    help="measurement scope (smoke = the bank's tripwire subset; full = authoritative)")
    ap.add_argument("--limit", type=int,
                    help="operational cap: run only the first N data points — a (qid,rep) unit "
                         "with all arms kept together (differential: N skill+noskill PAIRS, not N cells); "
                         "plumbing/debug, never publishable")
    ap.add_argument("--host")
    ap.add_argument("--worktree")
    ap.add_argument("--wiki-key", dest="wiki_key")
    ap.add_argument("--skill-zip", dest="skill_zip")
    ap.add_argument("--env-file", dest="env_file")
    ap.add_argument("--debug-profile", dest="debug_profile", default=None,
                    help="NON-CANONICAL escape hatch (e.g. 'full'): distinct fingerprint/run-id; never a headline.")
    ap.add_argument("--allow-source-drift", dest="allow_source_drift", action="store_true",
                    help="continue when the worktree != the wiki's generated commit; run is non-publishable.")


def build_study(args, *, resolve: bool = True):
    """Build the effective study from parsed args: overrides > local.yaml > preset,
    then tier/limit/debug/drift, then (optionally) resolve worktree + wiki_key."""
    overrides: dict = {"target": {}, "auth": {}}
    if args.host:
        overrides["target"]["host"] = args.host
    if args.worktree:
        overrides["target"]["worktree"] = os.path.abspath(args.worktree)
    if getattr(args, "wiki_key", None):
        overrides["target"]["wiki_key"] = args.wiki_key
    if getattr(args, "skill_zip", None):
        overrides["target"]["skill_zip"] = os.path.abspath(args.skill_zip)
    if getattr(args, "env_file", None):
        overrides["auth"]["env_file"] = os.path.abspath(args.env_file)

    study_path = args.study or CATEGORY_PRESETS[args.category]
    questions = os.path.abspath(args.questions) if args.questions else None
    study = load_study(study_path, overrides=overrides, questions=questions)
    runs = study.raw.setdefault("runs", {})
    if args.tier:
        runs["tier"] = args.tier
    if args.limit is not None:
        if args.limit <= 0:
            raise SystemExit("--limit must be a positive integer")
        runs["limit"] = args.limit
    if args.debug_profile:
        runs["debug_profile"] = args.debug_profile
    if getattr(args, "allow_source_drift", False):
        runs["allow_source_drift"] = True
    if resolve:
        resolve_target(study)      # read-only: fills worktree + wiki_key, no execution
    return study


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")


def safe_slug(raw: str, *, what: str = "run id") -> str:
    """A run id / id_prefix must be ONE safe path segment — no traversal, no absolute
    path, no separators — so it can never escape runs_dir."""
    base = os.path.basename(str(raw).rstrip("/"))
    if not base or base in (".", "..") or _UNSAFE.search(base):
        raise SystemExit(f"unsafe {what} {raw!r} — use a plain slug (letters, digits, . _ -)")
    return base


def resolve_run_dir(runs_dir: str, run_id: str) -> str:
    """Join + verify the run dir stays inside runs_dir (defense in depth for #9)."""
    run_dir = os.path.join(runs_dir, safe_slug(run_id))
    if os.path.realpath(run_dir + os.sep).find(os.path.realpath(runs_dir) + os.sep) != 0:
        raise SystemExit(f"run dir {run_dir!r} escapes runs_dir {runs_dir!r}")
    return run_dir

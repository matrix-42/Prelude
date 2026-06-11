"""Phase 6 regression guard: no hardcoded branch constants in
branch-decision code paths.

Rule: production branch identity must be derived from the user's
request or from a real git source (ls-remote / rev-parse). Hardcoding
`"main"` or `"master"` anywhere that *decides* a branch is forbidden —
it's exactly the bug class branch-as-identity is meant to prevent.

This test grep-scans a curated allow-list of "branch-decision" files
for the four literal forms `"main"`, `'main'`, `"master"`, `'master'`.
False positives must be zero: docstrings, error messages, and obviously
unrelated logic in other files are not scanned. If the scan grows new
false positives, add the offending file to `_ALLOWLIST_LINES` with a
clear comment explaining why.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
API_DIR = ROOT / "api"


# Files where a hardcoded branch literal would be a real branch-decision
# bug. Keep this list TIGHT — only files that legitimately participate
# in deciding which branch to clone/pull/checkout.
#
# `api/branch_resolve.py` is INCLUDED (it is the primary branch-decision
# file) — its known docstring / error-message references to 'main' /
# 'master' are exempt via _ALLOWLIST_LINES rather than by skipping the
# whole file. Any NEW hardcoded literal added there must be either
# explicitly allow-listed (with a justification comment) or removed.
_BRANCH_DECISION_FILES = [
    "api/api.py",
    "api/branch_resolve.py",
    "api/wiki_storage.py",
    "api/wiki_generator.py",
    "api/wiki_orchestrator.py",
    "api/wiki_fetch.py",
    "api/jobs/generate_wiki.py",
    "api/jobs/stale_update.py",
    "api/job_store.py",
    "api/job_executor.py",
    "api/job_scheduler.py",
    "api/git_log.py",
    "api/git_auth.py",
]

# Per-line exceptions. (filepath, substring) tuples.
# Add an entry here ONLY when a literal is *not* a branch decision
# (e.g. an unrelated identifier that happens to share the spelling,
# or a fixed string inside an error message that names the literal
# as an example to the user). Each entry MUST be justified in a
# comment above it.
#
# branch_resolve.py: its docstring mentions 'main' / 'master' as
# examples ("the bare branch name (e.g. 'main', 'master', '7.6')")
# and in narrative comments — those are stripped by the docstring/
# comment stripper below. The actual code in branch_resolve.py
# contains NO hardcoded 'main' or 'master' literal as a decision.
# So no allow-list entry is needed today.
_ALLOWLIST_LINES: list[tuple[str, str]] = [
    # `wiki_storage.migrate_legacy_repo_dirs` is a ONE-SHOT migration
    # of pre-Phase-3 wikis whose `generation.yaml` has no
    # `init.branch` / `git.branch`. We try to recover the branch
    # from the on-disk local git HEAD first; only if that fails do
    # we fall back to "main" — purely so the legacy wiki surfaces
    # in the UI at all (the alternative is leaving the dir 4-part
    # which the FE can no longer query). NOT a runtime decision —
    # it runs once at startup, the operator re-onboards if the
    # default is wrong, and the migration is idempotent thereafter.
    ("api/wiki_storage.py", 'branch = recovered or "main"'),
]


_FORBIDDEN = re.compile(r"""(["'])(main|master)\1""")


def _is_allowlisted(rel_path: str, line: str) -> bool:
    for af, snippet in _ALLOWLIST_LINES:
        if rel_path.endswith(af) and snippet in line:
            return True
    return False


def _strip_comments_and_docstrings(text: str) -> list[tuple[int, str]]:
    """Return (1-based line number, executable line text) for each line
    that is neither a `#`-comment nor inside a triple-quoted docstring.
    Errors strings (e.g. raise RuntimeError("...master...")) are still
    scanned — error strings about a *literal* 'main' would be a smell.
    """
    out: list[tuple[int, str]] = []
    in_triple_single = False
    in_triple_double = False
    for idx, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        # Track triple-quoted blocks. A line that opens AND closes the
        # block on the same line stays "out" of the block.
        if not (in_triple_single or in_triple_double):
            if stripped.startswith('"""') or stripped.startswith("'''"):
                # Detect single-line docstring like """foo""".
                q = stripped[:3]
                rest = stripped[3:]
                if q in rest:
                    continue  # opens and closes on this line — pure docstring
                if q == '"""':
                    in_triple_double = True
                else:
                    in_triple_single = True
                continue
        else:
            # Inside a triple-quoted block — check whether it closes.
            if in_triple_double and '"""' in stripped:
                in_triple_double = False
            elif in_triple_single and "'''" in stripped:
                in_triple_single = False
            continue

        if stripped.startswith("#"):
            continue
        out.append((idx, raw))
    return out


def test_no_hardcoded_branch_in_decision_files():
    """Scan branch-decision files for `"main"` / `'main'` / `"master"` /
    `'master'` literals. Each hit must be either inside a docstring/
    comment (auto-skipped) or explicitly allow-listed."""
    offenders: list[str] = []
    for rel in _BRANCH_DECISION_FILES:
        p = ROOT / rel
        if not p.is_file():
            continue
        text = p.read_text(encoding="utf-8")
        for lineno, line in _strip_comments_and_docstrings(text):
            if not _FORBIDDEN.search(line):
                continue
            if _is_allowlisted(rel, line):
                continue
            offenders.append(f"{rel}:{lineno}: {line.strip()}")

    assert not offenders, (
        "Hardcoded branch constants found in branch-decision code paths.\n"
        "Branch identity must come from user input or git resolution, "
        "never a hardcoded 'main' / 'master'.\n"
        "Offenders:\n  " + "\n  ".join(offenders)
    )


def test_branch_resolve_is_in_scan_list():
    """Phase 4 C1 regression: the primary branch-decision file
    `api/branch_resolve.py` MUST be in the scanned list. The earlier
    exclusion was a false negative — branch_resolve is exactly where
    a stray hardcoded literal would be most dangerous. Known
    docstring / example mentions of 'main' / 'master' there are
    handled via line-specific allow-list entries, not by skipping
    the whole file."""
    assert (ROOT / "api/branch_resolve.py").is_file()
    assert "api/branch_resolve.py" in _BRANCH_DECISION_FILES


def test_job_model_intentionally_excluded():
    """`api/job_model.py` is the branch_id hashing primitive. Its
    docstring deliberately uses 'main' / 'master' as examples; we
    leave the whole file out rather than maintain a per-line
    allow-list, because no decision logic lives there — only the
    branch -> hash function."""
    assert (ROOT / "api/job_model.py").is_file()
    assert "api/job_model.py" not in _BRANCH_DECISION_FILES


def test_allowlist_entries_are_real():
    """Sanity-check the `_ALLOWLIST_LINES` table: each entry must
    refer to an existing file AND its snippet must actually appear in
    that file. If a stale entry hides a real bug, future grep will
    miss it — this test fails fast on stale allow-list rows."""
    stale = []
    for rel, snippet in _ALLOWLIST_LINES:
        p = ROOT / rel
        if not p.is_file():
            stale.append(f"file not found: {rel}")
            continue
        text = p.read_text(encoding="utf-8")
        if snippet not in text:
            stale.append(f"snippet not found in {rel}: {snippet!r}")
    assert not stale, (
        "Stale entries in _ALLOWLIST_LINES — remove or update:\n  "
        + "\n  ".join(stale)
    )

# Prelude Test Issues

> Issues found in the source code (not in tests). Format: short ID, one-line
> summary, repro command, suggested owner file:line. New issues append to the
> bottom; resolved issues stay (with a "Resolved in" note) for audit trail.

## Open

_(none)_

## Open questions to design/impl team

All four §13 items from `docs/TEST_COVERAGE.md` are now answered.
TC-Q1, TC-Q3, TC-Q4 were resolved earlier; TC-Q2 was upgraded to
TC-001 (security) and resolved in `9c90eb4`.

| ID | Question | Status |
|----|----------|--------|
| TC-Q2 | What does `/local_repo/structure` return for paths outside any allowed root? | **Resolved** — see TC-001 below. 403 returned. |

## Resolved

### TC-001 — `/local_repo/structure` allow-list (security)

**Resolution:** allow-list shipped in commit `9c90eb4`. Endpoint
now returns:
- 400 if `path` missing.
- 404 if `path` doesn't exist or isn't a directory.
- **403 if `path` exists but is outside the allow-list.**
- 200 + tree otherwise.

Allow-list configured via `PRELUDE_LOCAL_REPO_ROOTS` (colon-separated;
PATH-style). Default if unset: `~/git`, `~/code`, `~/IdeaProjects`,
`~/projects`, `~/src`, `~/work`, `~/workspace`, `~/Documents/code`,
`~/Documents/projects`. Each candidate is `realpath`'d so symlinks
inside roots cannot escape.

403 body includes `configured_roots` and a hint pointing at the
env var, intentionally — threat model is localhost-dev with no
auth; the user setting up needs to see why the path was rejected.
For a non-localhost deploy, suppressing this detail is a follow-up.

**Covered by:** `tests/api/test_local_repo_qa.py::test_local_repo_structure_outside_allowed_roots_returns_403`
(un-skip after pulling `9c90eb4`).

**QA action needed:** the existing test
`test_local_repo_structure_valid_path_returns_tree` uses
`tmp_path` (`/private/var/folders/...` on macOS), which now hits
the 403 path. One-line fix in the test or fixture:
`monkeypatch.setenv("PRELUDE_LOCAL_REPO_ROOTS", str(tmp_path))`.

### TC-Q1 — concurrent identical `POST /api/wiki/generate`

**Resolution:** dedupes via `params_hash` on the active-job index `(job_type, repo_key, params_hash)`. Same params → 200 with existing `job_id`; different `custom_guidance`/`excluded_dirs`/`model`/`provider` → 409 with `{error, existing_job_id, existing_params}`. `repo_url` is cosmetic (excluded from hash).
- **Covered by:** `tests/api/test_idempotency_http_qa.py` (6 tests).
- **Pointer:** `docs/QA_HANDOFF.md` IMPL response 2026-04-29.

### TC-Q3 — `DELETE /api/wiki/jobs/{id}` and the `claude` subprocess

**Resolution:** yes, the subprocess is killed. Path: DELETE → `executor.cancel(job_id)` → `task.cancel()` → `CancelledError` at next `await` inside `wiki_llm.call_llm` → `call_llm`'s `finally` runs `_kill_subprocess(proc)` → `proc.terminate()`, then `proc.kill()` after 2s grace.
- **Covered by:** `tests/api/test_cancel_during_llm_qa.py` (5 tests).
- **Pointer:** slice 7 (`e172eed`); `docs/QA_HANDOFF.md` IMPL response 2026-04-29.

### TC-Q4 — `GET /api/wiki/status/{old_job_id}` after restart

**Resolution:** depends on which side of the cutover the job was on.
- **New-path job** (created post-slice-8): persists in JobStore. After restart, returns the reconciled state — `PENDING(URGENT, RETRY)` after a graceful shutdown, `FAILED(crash_recovery)` after a crash. `wiki_structure` and `completed_pages` come from disk.
- **Pre-cutover legacy in-memory job**: `_jobs` rebuilds empty on restart; legacy fallback misses; **404**.
- **Covered by:** `tests/api/test_restart_survival_qa.py` (7 tests, control plane) + `tests/api/test_status_bridge_qa.py` (6 tests, disk authority).
- **Pointer:** `docs/QA_HANDOFF.md` IMPL response 2026-04-29.

# Prelude Test Issues

> Issues found in the source code (not in tests). Format: short ID, one-line
> summary, repro command, suggested owner file:line. New issues append to the
> bottom; resolved issues stay (with a "Resolved in" note) for audit trail.

## Open

### TC-001 — `/local_repo/structure` has no path allow-list (security)

- **File:** `api/api.py:254`
- **Repro:** `curl 'http://localhost:8001/local_repo/structure?path=/etc'` returns the directory tree of `/etc` if the server process can read it.
- **Expected:** restrict to a configured set of allowed roots (e.g. `~/git`, `~/code`, the repos already registered in `/api/processed_projects`). Anything outside → 403.
- **Actual:** the handler only checks `os.path.isdir(path)`. Any path the server can `stat()` is exposed. No allow-list, no deny-list, no traversal protection.
- **Severity:** medium-high if the API is exposed beyond localhost. On a developer-localhost deployment with no auth this is "by design," but a UI accidentally surfacing this query (or a CSRF-style attack via the dev server) reads arbitrary directory trees.
- **Owner suggestion:** `api/api.py:254` (`get_local_repo_structure`). Surfaced by QA TC-Q2 in `docs/TEST_COVERAGE.md` §13.

## Open questions to design/impl team

TC-Q2 remains open as **TC-001** above (security: `/local_repo/structure`
allow-list missing). TC-Q1, TC-Q3, TC-Q4 were answered by IMPL in
`docs/QA_HANDOFF.md` (2026-04-29) and have been moved to "Resolved" below.
The remaining §13 items from `docs/TEST_COVERAGE.md`:

| ID | Question | Status |
|----|----------|--------|
| TC-Q2 | What does `/local_repo/structure` return for paths outside any allowed root? | **OPEN as TC-001 above** — security item; allow-list does not exist. |

## Resolved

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

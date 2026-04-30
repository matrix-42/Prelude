# Prelude Test Report

> Regenerate this file after every full `make test` run. Format defined in
> `docs/TEST_COVERAGE.md` §10.

## Summary

Last run: **367 passed, 0 failed, 1 skipped (MD-Q1: HTML-block opacity in `parse_sections`).**

- Impl-owned: 211 tests across 11 files (slices 11/12a/12b/12c added test_source_file_index, test_git_log, test_wiki_markdown, test_stale_update, plus integration extensions).
- QA-owned: 163 tests across 23 files (`*_qa.py`) + 31 E2E skeletons across 4 spec files. E-A1..E-A20 unblocked by slices 13a/b/c (frontend); E-A21..E-A31 still `test.skip` pending 13d (QuotaBanner) + 13e (IdempotencyConflictModal).

## Coverage by area

| Area | Tests | Pass | Notes |
|------|-------|------|-------|
| Smoke / harness | 5 | 5 | conftest fixtures + network block + LLM stub |
| Job model (unit) | 28 | 28 | impl-agent owned |
| Job store (api) | 43 | 43 | impl-agent owned |
| Job executor (impl) | 16 | 16 | impl-agent owned |
| **Job executor (QA gaps)** | 9 | 9 | run-loop e2e, multi-provider parallelism, scope=job, dequeue-exception survival, partial-drain, cancel-RATE_LIMITED, cancel-terminal returns False, strict drain semantics |
| Job scheduler (impl) | 11 | 11 | impl-agent owned |
| **Job scheduler (QA gaps)** | 8 | 8 | run-loop e2e, stop() liveness, PoisonPillError continuation, mark_schedule_fired advancement, params flow, multi-due-fires, schedule isolation, promote/cron try/except split |
| GENERATE_WIKI handler (impl) | 7 | 7 | bridge translation + handle_generate_wiki paths |
| **GENERATE_WIKI handler (QA)** | 6 | 6 | success flush, error propagation, CancelledError surfacing, mirror-cancel-on-error, mirror-crash isolation, no-swallow-CancelledError |
| **HTTP idempotency (QA, §4.3)** | 6 | 6 | same-params 200, custom_guidance/excluded_dirs/model 409, cosmetic repo_url same job, post-COMPLETED creates fresh job |
| **Status bridge (QA, §4.4)** | 6 | 6 | disk-authoritative — disk pages with empty progress, manifest filtering, missing files, empty files, 404, current_step preserved |
| **Cancel during LLM (QA, §5.4)** | 5 | 5 | `_kill_subprocess` None/finished/terminate-timeout/kill fallback; `executor.cancel` kills in-flight subprocess |
| **Restart survival (QA, §5.1)** | 7 | 7 | crash + graceful reconcile; shutdown_clean propagation; URGENT priority on resume |
| **Jobs + schedules CRUD (QA, §4.1+§4.2)** | 17 | 17 | filters, pagination, 422 invalid cron + no-overwrite, list/PUT/404 |
| Integration (impl, slice 10) | 6 | 6 | full lifespan + dispatch + scheduler |
| **§3.1 auth (QA)** | 5 | 5 | status default + auth-enabled; valid/invalid/missing token |
| **§3.3 guidance (QA)** | 5 | 5 | empty default; round-trip; size cap; missing fields/queries → 422 |
| **§3.4 lookup (QA)** | 8 | 8 | list-all, list/{key} known/unknown/malformed, page/{key}/{id}, search; 404/422 |
| **§3.5 wiki cache (QA)** | 5 | 5 | null when ungenerated; POST→GET round trip; DELETE→null; unknown 404; missing field 422 |
| **§3.6 local_repo (QA)** | 4 + 1 skip | 4 | missing path 400, nonexistent 404, valid 200; allow-list test skipped pending TC-001 |
| **§3.7 export (QA)** | 4 | 4 | markdown/json attachments, invalid format 422, missing fields 422 |
| **§3.7 processed_projects (QA)** | 2 | 2 | empty + populated shape |
| **§3.7 misc (QA)** | 3 | 3 | /lang/config, /health, / endpoint catalogue |
| **§5.7 multi-module orchestration (QA)** | 6 | 6 | static AST check (no `start_generation` call), `_generate_module` uses `_generate_single_repo` directly, no extra jobs-table rows, CancelledError + RuntimeError propagation |
| §5.2 rate-limit resume e2e (dedicated QA file) | 0 | 0 | impl `test_integration.py::test_rate_limit_resume_via_scheduler` covers the contract; dedicated QA file deferred (P3 per IMPL plan) |
| §5.3 transient retries / backoff (dedicated QA file) | 0 | 0 | impl `test_job_executor.py::test_run_retryable_path_sets_pending_with_retry_at` covers; dedicated QA file deferred (P3) |
| §7 `[FUTURE]` job types list | ✓ | – | `tests/api/test_future_jobs.md` enumerated (STALE_UPDATE, FAQ_UPDATE, CORRECTIONS, FULL_REGEN) — P1 done |
| §6 E2E (Playwright) | 0 | 0 | scaffolded (`tests/e2e/`); chromium not installed; deferred per IMPL plan (parallel UI work track) |
| **Phase A backend (UI plan §3)** | 6 | 0 / 6 skipped | quota endpoint skeletons; pending `GET /api/quota` impl + UI-Q1 contract decision |
| **Phase A E2E (UI plan §4)** | 31 | 0 / 31 skipped | 4 spec files (jobs_page, job_detail_drawer, quota_banner, idempotency_modal); pending Phase A frontend + `PRELUDE_TEST_HANDLER` env hook |

## Failures

_(None recorded yet.)_

## Skipped reasons

| Test | Reason |
|------|--------|
| `tests/api/test_wiki_markdown_qa.py::test_html_block_does_not_create_phantom_headings` | MD-Q1 — should `parse_sections` treat HTML blocks as opaque (CommonMark §4.6)? Pending IMPL decision in `docs/QA_HANDOFF.md`. |
| `tests/e2e/specs/jobs_page.spec.ts` + `job_detail_drawer.spec.ts` (20 tests) | Frontend ready (slices 13a/b/c), but running needs `make install-e2e` + `tests/e2e/fixtures/server.ts`. Deferred until slices 13d + 13e land so all 31 specs run in one pass. |
| `tests/e2e/specs/quota_banner.spec.ts` (5 tests) | Awaiting slice 13d — QuotaBanner component. |
| `tests/e2e/specs/idempotency_modal.spec.ts` (6 tests) | Awaiting slice 13e — IdempotencyConflictModal. |

## Issues filed

See `tests/ISSUES.md`. Open: TC-001 (`/local_repo/structure` no path allow-list).

## Source-doc drift

- ~~`docs/TEST_COVERAGE.md` §1.4 says to stub `wiki_llm.call_claude_cli` — actual is `call_llm`.~~ **Fixed by IMPL.**
- ~~`docs/SCHEDULER.md` `wiki_llm.py` example uses `call_claude_cli`.~~ **Fixed by IMPL.**
- `docs/SCHEDULER.md` §"Conflict log" line refs spot-checked against current code — `wiki_generator.py:58/102/132/413` still match. No drift.

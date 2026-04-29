# Prelude Test Report

> Regenerate this file after every full `make test` run. Format defined in
> `docs/TEST_COVERAGE.md` §10.

## Summary

Last run: **145 passed, 0 failed, 0 skipped**.

## Coverage by area

| Area | Tests | Pass | Notes |
|------|-------|------|-------|
| Smoke / harness | 5 | 5 | conftest fixtures + network block + LLM stub |
| Job model (unit) | 28 | 28 | impl-agent owned |
| Job store (api) | 43 | 43 | impl-agent owned |
| Job executor (impl) | 16 | 16 | impl-agent owned |
| **Job executor (QA gaps)** | 9 | 9 | run-loop e2e, multi-provider parallelism, scope=job, dequeue-exception survival, partial-drain, cancel-RATE_LIMITED, cancel-terminal returns False, strict drain semantics |
| Job scheduler (impl) | 11 | 11 | impl-agent owned |
| **Job scheduler (QA gaps)** | 8 | 8 | run-loop e2e, stop() liveness, PoisonPillError continuation, mark_schedule_fired advancement, params flow, multi-due-fires, schedule isolation, promote/cron try/except split (un-skipped after ec1b5d2) |
| **GENERATE_WIKI handler (QA)** | 6 | 6 | first coverage of the slice 5 bridge — success flush, error propagation, CancelledError surfacing, mirror-cancel-on-error, mirror-crash isolation, no-swallow-CancelledError |
| **HTTP idempotency (QA, §4.3)** | 6 | 6 | same-params 200, custom_guidance/excluded_dirs/model 409, cosmetic repo_url same job, post-COMPLETED creates fresh job |
| Integration (impl, slice 10) | 6 | 6 | impl-agent owned |
| `[NOW]` legacy in-memory API surface (auth/guidance/lookup/cache/local_repo/misc) | 0 | 0 | not yet authored — Task B; legacy paths still reachable via fallback |
| `[LATER]` §4.1 jobs CRUD, §4.2 schedules CRUD | 0 | 0 | unblocked by slice 8; next QA pass |
| `[LATER]` §4.4 disk-authoritative status bridge after restart | 0 | 0 | unblocked by slice 8; next QA pass |
| `[LATER]` §5.1 restart survival via lifespan | 0 | 0 | unblocked by slice 9 |
| `[LATER]` §5.2 rate-limit resume e2e | 0 | 0 | unblocked by slices 7+9 |
| `[LATER]` §5.4 cancel-during-LLM with subprocess kill | 0 | 0 | unblocked by slice 7 |
| `[FUTURE]` test list (STALE_UPDATE etc.) | – | – | Task E |
| E2E (Playwright) | 0 | 0 | scaffolded, install deferred |

## Failures

_(None recorded yet.)_

## Skipped reasons

_(None recorded yet.)_

## Issues filed

See `tests/ISSUES.md`.

## Source-doc drift

- `docs/TEST_COVERAGE.md` §1.4 says to stub `wiki_llm.call_claude_cli`. The
  actual function is `wiki_llm.call_llm` (api/wiki_llm.py:81). The conftest
  stubs the right name; the doc should be updated.
- `docs/SCHEDULER.md` §"Conflict log" line refs (e.g. `wiki_generator.py:413`)
  may have drifted as the file evolved — re-validate before next migration step.

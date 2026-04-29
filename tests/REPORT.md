# Prelude Test Report

> Regenerate this file after every full `make test` run. Format defined in
> `docs/TEST_COVERAGE.md` §10.

## Summary

_(Populated by the next run.)_

- Total: 0
- Passed: 0
- Failed: 0
- Skipped (`[LATER]`): 0
- Skipped (`[FUTURE]`): 0

## Coverage by area

| Area | NOW pass | NOW total | LATER skel | LATER passing today |
|------|----------|-----------|------------|---------------------|
| Auth | 0 | 0 | 0 | 0 |
| Wiki generate / status / cancel (in-memory) | 0 | 0 | 0 | 0 |
| Guidance | 0 | 0 | 0 | 0 |
| Lookup | 0 | 0 | 0 | 0 |
| Cache | 0 | 0 | 0 | 0 |
| Local repo | 0 | 0 | 0 | 0 |
| Misc (lang, export, processed_projects, health, /) | 0 | 0 | 0 | 0 |
| Job model (unit) | 28 | 28 | – | – |
| Job store (unit/api) | 43 | 43 | – | – |
| Job executor | – | – | 0 | 0 |
| Scheduler / cron | – | – | 0 | 0 |
| Rate-limit resume | – | – | 0 | 0 |
| Idempotency at HTTP layer | – | – | 0 | 0 |
| Status bridge after restart | – | – | 0 | 0 |
| E2E (Playwright) | 0 | 0 | 0 | 0 |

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

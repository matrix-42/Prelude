# Prelude Test Issues

> Issues found in the source code (not in tests). Format: short ID, one-line
> summary, repro command, suggested owner file:line. New issues append to the
> bottom; resolved issues stay (with a "Resolved in" note) for audit trail.

## Open

_(None recorded yet.)_

## Open questions to design/impl team

These are the four §13 items from `docs/TEST_COVERAGE.md` — affected `[NOW]`
tests carry `@pytest.mark.blocked(reason="see tests/ISSUES.md TC-Q*")` until
answered. The QA agent will read the code and document empirical behavior
where unambiguous; genuinely race-dependent or design-dependent answers
remain blocked.

| ID | Question | Affected tests |
|----|----------|----------------|
| TC-Q1 | Does `POST /api/wiki/generate` dedupe a second concurrent identical request, or create two jobs? | `test_wiki_generate.py::test_concurrent_same_params` |
| TC-Q2 | What does `/local_repo/structure` return for paths outside any allowed root — 403, 404, 500, or 200 with empty? | `test_local_repo.py::test_path_outside_allowed_roots` |
| TC-Q3 | Does `DELETE /api/wiki/jobs/{job_id}` actually kill the in-flight `claude` subprocess, or only flip the in-memory status? | `test_wiki_cancel.py::test_cancel_kills_subprocess` |
| TC-Q4 | After server restart, what does `GET /api/wiki/status/{old_job_id}` return when the in-memory job is gone? | `test_wiki_status.py::test_status_after_restart_in_memory_job` |

## Resolved

_(None recorded yet.)_

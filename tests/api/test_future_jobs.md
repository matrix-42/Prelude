# `[FUTURE]` job-type test enumeration

Per `docs/TEST_COVERAGE.md` §7. List-only — no test bodies. The next
implementer of each job type takes the appropriate file out of this
enumeration and writes the bodies.

Each job type needs four classes of test:

1. **Trigger** — manual create + dispatch via the executor reaches COMPLETED.
2. **Schedule** — cron firing creates a job with `trigger=SCHEDULED`.
3. **Resume** — interrupted run resumes from disk + advisory `resume_context`.
4. **Idempotency** — `params_hash` for this job type is correctly partitioned
   from `GENERATE_WIKI`'s hash (a same-`(repo_key, params_hash)` POST returns
   the existing id; a different-params POST returns 409).

---

## STALE_UPDATE

Trigger: a git diff against `last_generated_commit` flags pages whose
`filePaths` include a touched file. Top-N (configurable; default 10) are
selected by importance × recency.

Tests:

- `tests/api/test_stale_update.py::test_top_n_selection_by_importance_and_recency`
- `tests/api/test_stale_update.py::test_no_changed_files_completes_without_llm`
- `tests/api/test_stale_update.py::test_single_page_regen_writes_one_md_file`
- `tests/api/test_stale_update.py::test_idempotency_distinct_from_generate_wiki`
- `tests/api/test_stale_update.py::test_schedule_fires_with_trigger_scheduled`
- `tests/api/test_stale_update.py::test_resume_skips_already_regenerated_pages`

## FAQ_UPDATE

Trigger: telemetry counts of "questions hitting near-empty results" cross
a threshold. Generates `pages/faq.md` from the surfaced queries. **No LLM
call** — pure aggregation. Bypasses the per-provider lock entirely.

Tests:

- `tests/api/test_faq_update.py::test_no_llm_call_in_path` (assert
  `wiki_llm.call_llm` not invoked even with `_disarmed_llm`)
- `tests/api/test_faq_update.py::test_does_not_acquire_provider_lock`
  (concurrent GENERATE_WIKI runs unblocked)
- `tests/api/test_faq_update.py::test_writes_faq_md_only`
- `tests/api/test_faq_update.py::test_threshold_skip_when_below_min_count`
- `tests/api/test_faq_update.py::test_idempotency_partition`
- `tests/api/test_faq_update.py::test_schedule_fires_with_trigger_scheduled`

## CORRECTIONS

Trigger: user submits a confirmed correction for a specific page. Re-runs
single-page generation with the correction text injected as additional
guidance. Disk artifact for that page is overwritten (atomic rename).

Tests:

- `tests/api/test_corrections.py::test_single_page_regen_with_guidance_injection`
- `tests/api/test_corrections.py::test_atomic_overwrite_no_partial_state`
- `tests/api/test_corrections.py::test_unrelated_pages_untouched`
- `tests/api/test_corrections.py::test_idempotency_partition_per_page_id`
- `tests/api/test_corrections.py::test_resume_after_rate_limit_uses_resume_context`
- `tests/api/test_corrections.py::test_history_event_records_correction_text`

## FULL_REGEN

Trigger: weekly schedule (or manual). Clears `generation.yaml` then runs
`GENERATE_WIKI` for the entire repo. Different `params_hash` than a normal
GENERATE_WIKI (so an in-flight regular regen doesn't 409 a scheduled
full regen for the same repo).

Tests:

- `tests/api/test_full_regen.py::test_clears_generation_yaml_first`
- `tests/api/test_full_regen.py::test_then_runs_generate_wiki_for_all_modules`
- `tests/api/test_full_regen.py::test_idempotency_partition_distinct_from_generate_wiki`
- `tests/api/test_full_regen.py::test_default_weekly_schedule_seeded_on_repo_register`
- `tests/api/test_full_regen.py::test_resume_after_crash_re_clears_then_resumes`
- `tests/api/test_full_regen.py::test_disabled_schedule_blocks_cron_fire`

---

## Cross-cutting tests (one per file)

For every new job type, also add to its file:

- `test_invalid_transitions_rejected` — fuzz the state machine for this type.
- `test_handler_does_not_swallow_cancelled_error` — same contract as
  GENERATE_WIKI in `tests/api/test_generate_wiki_qa.py`.
- `test_handler_subprocess_terminated_on_cancel` (if the type calls
  `wiki_llm.call_llm` — STALE_UPDATE, CORRECTIONS, FULL_REGEN).
- `test_progress_events_emitted_at_each_step`.

## Out of scope for this enumeration

- Performance/load characterization for FAQ_UPDATE (telemetry burst handling).
- Multi-tenant scheduling fairness (separate doc).
- E2E UI flows for each new job type (`tests/e2e/specs/<type>.spec.ts` —
  ship with the corresponding UI work).

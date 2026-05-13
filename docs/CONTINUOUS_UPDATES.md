# Continuous Wiki Updates

Every onboarded repo should have its wiki kept current automatically: pull daily, diff against last update, refresh affected pages.

All wikis use the unified multi-module storage layout (`modules/{name}/pages/`, `generation.yaml`). There is no single-module vs multi-module branching in any update code.

---

## 1. How diff tracking works

Every wiki remembers a **baseline commit** — the git SHA the wiki was last brought up-to-date against. On first generation this is the HEAD at generation time. After each update run it advances only when all affected pages are fully drained.

**Baseline storage:** `generation.yaml` under a top-level `stale_update_state` key. All wikis (regardless of module count) use this same key. The unified helpers `load_wiki_state()` / `save_wiki_state()` in `wiki_storage.py` handle all cases — no type-branching in feature code. There is no `type` field in `generation.yaml`; the field was dropped when single/multi-module paths were unified.

When an update runs:
1. Pull the latest commits from remote (fast-forward only — see pull policy below).
2. Diff between baseline and current HEAD → changed files.
3. Find candidate pages via source-file index intersection (mechanical hint, not a hard constraint).
4. Run selector LLM call — LLM actively explores the wiki, uses candidates as a starting point, may add pages outside the candidate list; caps at 10 pages.
5. Run one updater LLM call per selected page.
6. Run cross-module pass on `__repo__` synthesis pages (Phase C, see §3); caps at 5 pages.
7. Advance baseline to current HEAD **only after all pages are updated**. If the 10-page cap caused some candidates to be skipped, store the remainder as `pending_pages` in `stale_update_state`. On the next run, drain `pending_pages` before computing a fresh diff — advance baseline only when `pending_pages` is empty.

**Pull policy** (all cases handled gracefully — pull failure is non-fatal):

| Situation | Behaviour |
|-----------|-----------|
| No remote configured | Skip pull, log warning, proceed with local clone |
| Detached HEAD | Skip pull, proceed |
| Local uncommitted changes | Skip pull (ff-only would fail), proceed |
| Local branch diverged from remote | Skip pull, proceed |
| Network / auth failure | Skip pull, log warning, proceed |
| Already up to date | Treat as success |

**Backlog cap:** `pending_pages` drains at most 10 pages per run — same cap as a fresh diff. If a large change touches 50 pages, it takes up to 5 daily runs to catch up. Acceptable trade-off; avoids unbounded single-run cost.

**Multi-module baseline granularity:** one baseline SHA per wiki (covers all modules). Stored as a single `stale_update_state` key in the root `generation.yaml`.

**Migration:** Existing repos with no `stale_update_state` get no backfill. The first run establishes the baseline from HEAD at that time (initial diff will cover all commits since generation — acceptable). Existing schedules are not migrated to staggered times; staggering applies only to newly created schedules.

---

## 2. How to trigger an update

**Manual:** user clicks "Update now" on the repo detail page. Already works.

**Scheduled:** the repo has a cron schedule. The scheduler fires a `STALE_UPDATE` job automatically. Already works.

**Auto-schedule at onboarding (P3 / follow-up):** after the first wiki is generated, prompt "Enable daily auto-updates?" and create the schedule on confirmation. The existing `AutoUpdateCard` already covers the enable flow — this is additive UX, deferred.

---

## 3. How related pages are found from a diff

The **source-file index** records which source files each wiki page was generated from. Given a diff:

**Phase A — selector call (1 LLM call):**
- Input: commit log, changed file list, candidate page IDs (from source-file intersection), **wiki root path**
- The selector has `Read`, `Grep`, `Glob` tool access and is instructed to **actively explore** the wiki: read page files, grep for symbols, traverse `modules/*/pages/`. Candidates are a starting hint — the LLM may confirm, drop, or add pages that aren't mechanical candidates (e.g., an architecture page affected by a renamed service even though it isn't in any source-file index).
- Output: pages to update, sorted by priority (1 = most urgent), capped at **10** per run
- The LLM decides — no mechanical scoring

**Phase B — updater calls (1 LLM call per selected page):**
- Input: current page content + diff for that page's source files (empty string if none — the LLM uses the commit log and can read source files via tool use)
- Output: targeted section edits or full rewrite
- Only changed pages are written to disk

**Phase C — cross-module update pass (1 selector call + up to 5 updater calls):**
After Phase B, a separate pass covers `__repo__` synthesis pages (architecture overviews, cross-module summaries). These live in `{wiki_root}/pages/` and are not in any module's source-file index.
- **Cross-module selector** (new LLM call): gets full diff + commit log + list of module pages just updated + path to all `__repo__` pages. LLM explores those pages and returns which (up to **5**) need refreshing.
- Each selected `__repo__` page runs through the same `_update_page_in_place()` as Phase B.
- Phase C is a no-op for single synthetic-root wikis (empty `pages/` dir at wiki root).
- Baseline interaction: same cap and `pending_pages` rules apply across all three phases.

**Path matching note:** The source-file index stores verbatim path strings. If the repo was cloned to a different path than when the index was built, paths may not match. Known limitation — deferred fix is to store paths relative to repo root at index-build time.

---

## 4. Staggering update times across repos

The executor serialises LLM jobs per provider (single Claude subscription → sequential). A large fleet all scheduled at `0 2 * * *` means the last repo may not finish before the next day's window opens.

**Strategy:** when a schedule is auto-created, hash the repo key to a minute offset within a configurable window (default: 1am–5am, 240-minute spread). Produces a stable, predictable time per repo with no coordination logic.

Example — 10 repos: `1:07, 1:31, 1:58, 2:24, 2:49, 3:15, 3:42, 4:08, 4:34, 4:58`.

The assigned time is shown to the user ("Daily at 2:34am — auto-assigned") and can be overridden.

---

## 5. What makes this feel like a real product (P3)

**Freshness on the home page:** every repo card shows "Updated 3 days ago • 12 new commits" or "Up to date." Requires enriching `/api/processed_projects` to join in schedule state and `last_run_at`. Currently the endpoint returns only cache metadata and git info.

**Distinguish checked vs changed:** three distinct states visible on every card:
- "Up to date" — ran, found nothing to update
- "Updated N days ago" — ran and updated pages
- "Not checked recently" — needs attention

**Per-run summary:** job detail shows "3 pages updated across 7 commits — coordinator, auth-module." Stored in `progress.summary` on the job at handler completion. `JobProgress` has no `summary` field today — that is the model change needed.

**Failure on the home page:** failed scheduled update → red indicator on repo card, not buried in `/jobs`. Requires the enriched home-page endpoint to include last-job status.

**Smart no-op:** empty diff → job completes silently with "no source changes since last run." Does not clutter update history.

**Budget indicator:** "3 repos queued, ~45 min estimated." Makes the rate-limit window tangible.

**Enable/disable from home page:** toggling auto-update without navigating to the repo detail page.

---

## 6. UI changes

### Existing controls — keep, rename, or drop

| Control | Location | Change |
|---------|----------|--------|
| **Generate Wiki** | Home page form | Keep as-is — initial generation only |
| **Regenerate Context** | Repo detail sidebar | Rename → **"Regenerate wiki"** + tooltip: "Rebuilds all pages from scratch. Use Run update for incremental changes." |
| **Force rebuild** | Repo detail sidebar | Rename → **"Force full rebuild"** — no functional change |
| **Enable auto-update / Run now / Pause / Disable** | Repo detail — AutoUpdateCard | Keep as-is — already handles schedule CRUD well |
| **Schedule table** | /schedules page | Keep as-is |
| **Cancel / Resume / Retry** | Jobs drawer | Keep as-is |

### New UI — home page cards (P3)

Today the home page card shows: title, type, language, git branch/commit, "Processed on" date. Nothing about auto-update status or freshness. Add below the existing git line:

```
[Git: main @ abc1234]
[Auto: daily 2am • updated 3 days ago]   ← new chip (green if healthy)
[Auto: OFF]                               ← muted if no schedule
[Auto: FAILED 2 days ago]                ← red if last run failed
```

**Controls added to each home page card:**
- Auto-update on/off toggle — no navigation to repo detail required
- Last run time + "N new commits" delta (from enriched `/api/processed_projects`)
- Red failure indicator if last STALE_UPDATE job failed

**What this requires (backend):**
- `/api/processed_projects` enriched with `auto_update: { enabled, cron, next_run_at, last_run_at, last_run_status }` — see P3 implementation table below

### What does NOT need a new button

- **"Update now" from home page** — not needed; the AutoUpdateCard's "Run now" on the repo detail page is sufficient. Users who want a quick update can navigate there.
- **Onboarding prompt "Enable daily auto-updates?"** — deferred. AutoUpdateCard already covers the enable flow on the repo detail page immediately after generation.

---

## Implementation sequence

### P1 — Correctness (implement first)

| File | Change | Status |
|------|--------|--------|
| `api/wiki_storage.py` | `is_multi_module_storage()` → always `True`; `load_wiki_state()` / `save_wiki_state()`; unified multi-module layout; no `type` field | **Done** (`feat/job-system`) |
| `api/wiki_generator.py` | Always routes to orchestrator via `ensure_modules()`; removed single-module path | **Done** |
| `api/wiki_modules.py` | `ensure_modules()` — synthesizes synthetic-root module for flat repos; `type` field removed | **Done** |
| `api/wiki_orchestrator.py` | `is_single_root` guard skips cross-module pages for synthetic root; no `type` write | **Done** |
| `api/jobs/stale_update.py` | `_baseline_commit` / `_record_stale_run` use `load_wiki_state` / `save_wiki_state`; always uses `_resolve_multi_page_path` | **Done** |
| `api/git_log.py` | Add `pull(repo_path) -> bool` — `git pull --ff-only`, 30s timeout, returns False on any failure, never raises | Missing |
| `api/jobs/stale_update.py` | Call `pull()` at start (best-effort); `DEFAULT_MAX_PAGES` 5 → 10; thread `max_pages` into selector prompt | Missing |
| `api/jobs/stale_update.py` | Phase C cross-module pass: `_select_cross_module_pages()` + loop over `__repo__` pages | Missing |
| `api/wiki_prompts/stale_update_selector.md` | Strengthen exploration mandate; add `{max_pages}` variable | Missing |
| `api/wiki_prompts/stale_update_cross_module_selector.md` | **New.** Selector prompt for Phase C | Missing |

### P2 — Scheduling

| File | Change |
|------|--------|
| `api/job_store.py` | Hash-to-offset function for staggered cron assignment |
| `api/api.py` | Use staggered offset when auto-creating a `STALE_UPDATE` schedule at onboarding |

### P3 — Home page status + UI renames

| File | Change |
|------|--------|
| `api/job_model.py` | Add `summary: str | None` to `JobProgress` |
| `api/api.py` | Enrich `get_processed_projects()` with `auto_update: { enabled, cron, next_run_at, last_run_at, last_run_status }` |
| `src/app/api/wiki/projects/route.ts` | Add `auto_update` field to `ProcessedProject` type |
| `src/components/ProcessedProjects.tsx` | Add `auto_update` type; render freshness chip + on/off toggle + failure indicator on cards |
| `src/hooks/useProcessedProjects.ts` | Add `auto_update` field to `ProcessedProject` type |
| `src/app/[owner]/[repo]/page.tsx` | Rename "Regenerate Context" → "Regenerate wiki" (add tooltip); rename "Force rebuild" → "Force full rebuild" |

---

## Tests

| Test file | What to verify | Status |
|-----------|----------------|--------|
| `tests/api/test_wiki_storage_unification.py` | `is_multi_module_storage` always True; `load_wiki_state` / `save_wiki_state`; `list_all_wikis` all multi_module; nav flattening for single root | **Done** (26 tests) |
| `tests/api/test_wiki_modules.py` | `ensure_modules()`: synthesizes root when include=None + len<2; skips when include set; passes through len≥2 | **Done** (8 tests) |
| `tests/api/test_stale_update.py` | Baseline commit; empty-diff early return; selector/updater flow; resume after rate-limit | **Done** (partial — pull/cross-module missing) |
| `tests/api/test_stale_update_e2e.py` | End-to-end: real git repo + stubbed LLM; module page updated; db page unchanged; baseline advanced | **Done** |
| `tests/api/test_git_log.py` (new) | `pull()`: no-remote → False; ff-success → True; dirty tree → False; network error → False; never raises | Missing |
| `tests/api/test_stale_update.py` | Pull called at start; pull failure non-fatal; `DEFAULT_MAX_PAGES == 10`; Phase C skipped when `pages/` empty; Phase C selector called with module_updates list | Missing |
| `tests/api/test_stale_update_e2e.py` | E2E: module page + cross-module `__repo__` page both updated in same run | Missing |
| `tests/api/test_staggered_schedule.py` (new) | Hash-to-offset is deterministic; within 1am–5am window; different repo keys → different offsets | Missing |
| `tests/api/test_processed_projects_qa.py` | Enriched endpoint includes `auto_update` with `enabled`, `last_run_at`, `next_run_at` | Missing |

---

## What exists today vs what is new

| Piece | Status |
|-------|--------|
| Unified multi-module storage layout (all wikis) | **Done** — `feat/job-system` |
| `is_multi_module_storage()` always True; `type` field dropped | **Done** |
| `ensure_modules()` synthetic-root for flat repos | **Done** |
| Unified `generation.yaml` state (`load_wiki_state` / `save_wiki_state`) | **Done** |
| Multi-module baseline (`stale_update_state` in `generation.yaml`) | **Done** |
| Stale update always uses `_resolve_multi_page_path` | **Done** |
| Selector LLM call (pick pages from candidates) | Works |
| Selector actively explores wiki root via tool use | Works (prompt already has wiki_root + tools; mandate being strengthened) |
| Per-page updater LLM call (Phase B) | Works |
| Pull before diff (`git_log.pull()`) | **Missing** |
| Pull failure handling (all edge cases) | **Missing** |
| 10-page cap per run (raised from 5) | **Missing** — currently 5 |
| Cross-module update pass (Phase C) | **Missing** — new selector + reuses updater |
| Cap-safe baseline with `pending_pages` | **Missing** — current code advances baseline even when pages were capped |
| Scheduled trigger | Works |
| Manual trigger | Works |
| Page selection via source-file index | Works |
| Home page freshness status | **Missing** — requires enriched API |
| `JobProgress.summary` field | **Missing** |
| Failure visible on home page | **Missing** — requires enriched API |
| Staggered schedule assignment | **Missing** |

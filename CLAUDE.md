# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Prelude turns a source-code repository into a richly cross-referenced developer wiki (architecture diagrams, data models, business flows, reverse references) using an agentic multi-round LLM pipeline, and serves it to other AI agents as authoritative, hallucination-resistant context. Backend is FastAPI (`api/`), frontend is Next.js 15 / React 19 (`src/`). Output is Markdown on disk under `~/.prelude/wikicache/`.

**`README.md` is the authoritative architecture document** — it walks the end-to-end pipeline (Phases 1, 3–6), the 4-round large-tier per-page generation, the context pack, guidance wiring, resume/cache layout, and the LLM provider model, all with diagrams. Read it before changing generation logic. This file covers what the README does not: commands, conventions, and subsystems added since the README was last revised.

## Starting the server

**Always use the start script or source `.env` first. Never hardcode port numbers.**

```bash
./scripts/start.sh          # stops any running instance, then starts backend (FastAPI) + frontend (Next.js)
./scripts/stop.sh           # SIGTERM backend (in-flight job rescued → resumes next launch), free both ports
```

Ports come from `.env` / `.env.local` (copy `.env.example` to `.env` first):
- `PORT=8001` — FastAPI backend
- `FRONT_PORT=3000` — Next.js frontend
- `NEXT_PUBLIC_BACKEND_PORT=8001` — backend port exposed to the browser and Next.js API routes

`scripts/_load_env.sh` sources `.env` then `.env.local` (local overrides), and derives `NEXT_PUBLIC_BACKEND_PORT` from `PORT` if unset.

To restart the backend manually, source the env first:
```bash
source scripts/_load_env.sh
api/.venv/bin/python -m api.main --port $PORT
```

**Do NOT use `--port 8000`** — that is the wrong port and will make the frontend unable to reach the backend (it shows an empty home page with no repos). Logs go to `/tmp/prelude-backend.log` and `/tmp/prelude-frontend.log`.

## Running with a specific OAuth token

Store the token in `.env.local` as `CLAUDE_CODE_OAUTH_TOKEN=<token>` — `start.sh` loads `.env.local` automatically and passes it to the backend; it prints whether the token is set on each launch.

The wiki-generation subprocess strips `CLAUDECODE` and `CLAUDE_CODE_SESSION_ID` from its environment so it does **not** share the parent Claude Code session's rate-limit pool. LLM auth resolves in priority order: `ANTHROPIC_API_KEY` → `CLAUDE_CODE_OAUTH_TOKEN` → macOS keychain.

## Commands

One-time setup: `cd api && uv sync && cd .. && npm ci --legacy-peer-deps`

```bash
make test          # everything: pytest + BOTH Playwright tiers (release gate)
make test-api      # pytest only        — equivalent: cd api && uv run pytest
make test-e2e      # all Playwright E2E  — npx playwright test --config=tests/e2e/playwright.config.ts
make test-e2e-fast    # fast tier only: route-stubbed UI contracts (deterministic, no real backend state)
make test-e2e-golden  # golden tier only: real-backend user journeys (*.golden.spec.ts; LLM stubbed — zero tokens)
make test-deps     # cd api && uv sync --group dev
make install-e2e   # one-time: install Playwright + chromium

npm run lint       # next lint (eslint)
npm run build      # next build

# Run a single Python test (run from api/ so testpaths resolves to ../tests/api):
cd api && uv run pytest ../tests/api/test_smoke.py
cd api && uv run pytest ../tests/api/test_job_store.py::test_name -x
cd api && uv run pytest -m unit          # filter by marker
```

Test markers: `unit` (pure functions), `api` (in-process FastAPI), `integration` (executor + store + scheduler), `real_llm` (opt out of the disarmed-LLM autouse fixture to run real `wiki_llm.call_llm` against a stubbed `subprocess.Popen`), `slow` (crosses a real subprocess/git/shell/timeout boundary, >~4s — triage only, NOT excluded from the gate). By default LLM calls are disarmed in tests — opt in explicitly with `real_llm`. Note `unit`/`api`/`integration` are descriptive, **not** mutually-exclusive execution tiers (some tests carry both `unit`+`api`). The pytest config lives in BOTH `pytest.ini` (root-dir runs) and `api/pyproject.toml` (the gate runs from `api/`); they are kept equivalent and a drift guard (`tests/api/test_pytest_config_sync.py`) fails if they diverge. Test files ending `_qa.py` are the higher-level scenario suites; the conftest under `tests/api/` holds shared fixtures.

## Testing tiers — when to run what

Five tiers, cheap → expensive. Playwright specs split by filename: `*.golden.spec.ts` = golden tier (real backend spawned via `tests/e2e/fixtures/server.ts`, LLM replaced by the `PRELUDE_TEST_HANDLER=instant_complete` stub — golden never consumes LLM quota); everything else = fast tier. The fast tier is partitioned by backend behavior into worker-scoped **projects** (`fast-instant`, `fast-idempotency`, `fast-drawer`, `fast-stats`, `fast-quota`) that each start ONE shared stack (not one per spec, via `tests/e2e/fixtures/test.ts`); the six fully route-intercepted specs share `fast-instant` (+ a fail-closed API guard in `fixtures/routed.ts`), the rest run against a real stubbed backend. Each project pins `workers:1` and the global cap is `workers:3`, so the projects run concurrently on distinct ephemeral ports + tmp HOMEs — the gate never touches a developer's `:3000`.

1. **pytest unit** (`-m unit`, seconds) — pure functions.
2. **pytest full** (`make test-api`, ~60–65s with `-n4 --dist loadgroup` + a pinned serial group) — whole backend: in-process API contracts + executor/store/scheduler integration.
3. **Playwright fast** (`make test-e2e-fast` → `--project='fast-*'`, ~106s) — UI contracts (modals, request bodies, banners, error rendering) across the 5 worker-scoped projects.
4. **Playwright golden** (`make test-e2e-golden`, ~30s) — ONE authoritative end-to-end journey (`golden_flow.golden.spec.ts`) on a real backend: onboard via home form + Generate Context modal, regenerate (force_rebuild), STALE_UPDATE from a real commit, conflict report + reconcile, skill package, and the filter+guidance edit/persist/regenerate round-trip; plus delete-cascade cleanup.
5. **Container e2e** (Jenkins-built image, deployed container) — release path only; catches packaging/clean-checkout/proxy/volume issues no local tier can.

When to run (applies on any machine):
- **While iterating**: the targeted pytest file(s) + the affected fast spec.
- **Before committing** a substantive change: full pytest + fast tier + lint.
- **Before merging or pushing to `main`**: everything through the golden tier (tiers 2-4; i.e. `make test` green on the exact commit).
- **Container-relevant releases**: additionally tier 5 (see the validation ladder / deploy tooling notes, machine-local).

Golden-tier specs must clean up after themselves (kill their spawned stack AND remove their temp HOME) and must not touch the developer stack on the `.env` ports.

## Design invariants (do not violate)

- **Source code wins over everything.** Guidance shapes framing; the LLM's Read/Grep/Glob tool-use supplements; but if any layer contradicts the source file under a page, the source is ground truth.
- **The LLM emits content as text, never writes files.** Every `claude -p` subprocess runs with `--disallowedTools Write Edit NotebookEdit` and `cwd=<target repo>`. Pages are saved by the orchestrator, not by the LLM. Do not give the generation subprocess write tools.
- **Everything is regenerable.** A wiki is a pure function of (source tree, guidance). Resume = re-POST the same `/api/wiki/generate` body; completed pages on disk are skipped. Per-page `.md` files (not per-job blobs) make resume work at page granularity.
- **`claude-code-subscription` is the only LLM provider.** `wiki_llm.call_llm` raises `ValueError` for anything else. Earlier multi-provider branches were removed because the agentic reverse-reference search only works with Claude Code's tool surface.
- **Never hardcode `"main"` as a default branch.** Branch is resolved once at onboarding and persisted (see `branch_resolve.py`); `test_no_hardcoded_branch_constants.py` enforces this.

## Architecture beyond the README

The README's file map predates several subsystems. Key modules:

**Generation pipeline** (see README §§2–7 for the full flow):
- `wiki_generator.py` — job orchestrator; Phase 1 (static analysis) + Phase 3 (structure) + Phase 4 (pages).
- `wiki_llm.py` — the `claude -p` subprocess; `deep_generate_page` (4-round large-tier); Phases 4–6.
- `wiki_analysis.py` — Phase 1 Java classification (controller/service/entity/enum/DTO), callgraph, structure response parser.
- `wiki_orchestrator.py`, `wiki_postprocess.py` (INDEX.md + cross-link backfill), `wiki_markdown.py`, `wiki_fetch.py`, `wiki_storage.py` (cache layout).
- `wiki_prompts/` — all LLM prompt templates, one per round/synthesis pass.
- `wiki_guidance.py` — read/resolve/append per-repo guidance.

**Job lifecycle / scheduling**:
- `job_store.py` — SQLite-backed store, **sole owner of `jobs.db`**; all public methods async (sync sqlite wrapped in `asyncio.to_thread`). Owns status transitions, idempotency, events.
- `job_executor.py` — asyncio dispatch loop; per-provider LLM lock (no two LLM jobs burn the same quota concurrently); routes `RateLimitError`/`RetryableError`/`CancelledError`; two-phase shutdown with grace window.
- `job_scheduler.py` — periodic loop: re-queue rate-limited jobs, fire cron schedules (drives `croniter` itself).
- `job_model.py` — `PreludeJob`, `JobStatus`, `Priority`, `TriggerType`, transition rules, tz helpers.

**Repository identity, auth, secrets** (recent security/identity work — Phase 1–3 / T1–T3, D3):
- `branch_resolve.py` — canonical branch-as-identity resolution; fails closed rather than guessing `main`.
- `git_auth.py` — ephemeral HTTPS credential injection via an inline credential helper reading from process env; tokens never written to `.git/config` or visible in `ps`/argv. Used by clone and pull.
- `secret_store.py` — Fernet-encrypted-at-rest credential store; master key from `PRELUDE_SECRET_KEY` / `PRELUDE_SECRET_KEY_FILE`. **Fail-closed:** no key → store unavailable. Replaces plaintext tokens in `jobs.db` params.
- `git_info.py`, `git_log.py` — repo metadata and pull.

**Multi-module generation**:
- `wiki_modules.py` — `discover_modules` / `classify_tier` (skip/small/medium/large by file count) / `plan_module`, plus `generation.yaml` I/O and legacy-guidance migration. Reshapes guidance into a per-repo `guidance.md` co-located with the cache.

**Frontend** (`src/`, Next.js App Router):
- `src/app/[owner]/[repo]/` — repo page, hosts the guidance editor modal and regen flow.
- `src/app/api/` — Next.js server-side proxy routes to the FastAPI backend.
- `src/app/jobs/`, `src/app/schedules/`, `src/app/wiki/` — job/schedule/wiki views.
- `src/utils/backendUrl.ts` — derives backend URL from `window.location` + `NEXT_PUBLIC_BACKEND_PORT`. `next.config.ts` defines rewrites to the backend (contract tested in `test_next_rewrites_contract.py`).

## Tiers

`tier` on `/api/wiki/generate` selects the pipeline: `large` (15–30 pages, 4 LLM calls/page, 300+ files), `medium` (5–10 pages, single-shot), `small` (1–2 pages). A `large` run on ~2000 Java files takes 3–5 hours and reliably hits subscription rate limits mid-run — that is expected; re-POST to resume.

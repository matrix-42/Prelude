# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Prelude turns a source-code repository into a richly cross-referenced developer wiki (architecture diagrams, data models, business flows, reverse references) using an agentic multi-round LLM pipeline, and serves it to other AI agents as authoritative, hallucination-resistant context. Backend is FastAPI (`api/`), frontend is Next.js 15 / React 19 (`src/`). Output is Markdown on disk under `~/.prelude/wikicache/`.

`README.md` is the product/quick-start page. The deepest committed technical reference is this file's Module map below; read the module docstrings for details before changing generation logic.

## Starting the server

**Always use the start script or source `.env` first. Never hardcode port numbers.**

```bash
./scripts/start.sh          # stops any running instance, then starts backend (FastAPI) + frontend (Next.js)
./scripts/stop.sh           # SIGTERM backend (in-flight job rescued → resumes next launch), free both ports
```

Ports come from the committed `.env`, with `.env.local` as the gitignored per-machine override (secrets live only there):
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
make test          # release gate: frontend Vitest + full pytest + BOTH Playwright tiers
make test-unit     # frontend Vitest only (npm run test:unit)
make test-api      # backend pytest (cd api && uv run pytest -n 4 --dist loadgroup)
make test-e2e      # all Playwright E2E
make test-e2e-fast    # fast tier only (see Testing tiers)
make test-e2e-golden  # golden tier only (see Testing tiers)
make test-deps     # cd api && uv sync --group dev
make install-e2e   # one-time: install Playwright + chromium

npm run lint       # next lint (eslint)
npm run build      # next build

# Run a single Python test SERIALLY (from api/ so testpaths resolves to ../tests/api):
cd api && uv run pytest ../tests/api/test_smoke.py
cd api && uv run pytest ../tests/api/test_job_store.py::test_name -x
cd api && uv run pytest -m unit          # filter by marker
```

Pytest markers: `unit` (pure functions), `api` (in-process FastAPI), `integration` (executor + store + scheduler), `real_llm` (opt out of the disarmed-LLM autouse fixture to run real `wiki_llm.call_llm` against a stubbed `subprocess.Popen`), `slow` (crosses a real subprocess/git/shell/timeout boundary — triage only, NOT excluded from the gate), `now_only` / `blocked` (parked tests; see their docstrings). By default LLM calls are disarmed in tests — opt in explicitly with `real_llm`. `unit`/`api`/`integration` are descriptive, **not** mutually-exclusive execution tiers. The pytest config lives in BOTH `pytest.ini` (root-dir runs) and `api/pyproject.toml` (the gate runs from `api/`); a drift guard (`tests/api/test_pytest_config_sync.py`) fails if they diverge. Test files ending `_qa.py` are the higher-level scenario suites; the conftest under `tests/api/` holds shared fixtures.

## Testing tiers — when to run what

Six tiers, cheap → expensive. This section is the canonical description; the Commands block above only maps them to make targets.

1. **Frontend Vitest** (`make test-unit`, seconds) — component/model unit tests under `tests/unit/`.
2. **pytest unit** (`-m unit`, seconds) — pure functions.
3. **pytest full** (`make test-api`, ~1 min) — whole backend: in-process API contracts + executor/store/scheduler integration.
4. **Playwright fast** (`make test-e2e-fast`, ~2 min) — UI contracts (modals, request bodies, banners, error rendering). Specs NOT named `*.golden.spec.ts` form this tier, partitioned by backend behavior into worker-scoped projects (`fast-instant`, `fast-idempotency`, `fast-drawer`, `fast-stats`, `fast-quota`) that each start ONE shared stack (via `tests/e2e/fixtures/test.ts`); the fully route-intercepted specs share `fast-instant` (+ a fail-closed API guard in `fixtures/routed.ts`). Each project pins `workers:1`, global cap `workers:3`, distinct ephemeral ports + tmp HOMEs — the gate never touches a developer's `:3000`.
5. **Playwright golden** (`make test-e2e-golden`, ~1 min) — ONE authoritative end-to-end journey (`golden_flow.golden.spec.ts`) on a real backend spawned via `tests/e2e/fixtures/server.ts`, LLM replaced by the `PRELUDE_TEST_HANDLER=instant_complete` stub (zero tokens): onboard, regenerate (force_rebuild), STALE_UPDATE from a real commit, conflict report + reconcile, skill package, filter+guidance round-trip, delete-cascade cleanup. Golden specs must clean up after themselves (kill their spawned stack AND remove their temp HOME) and must not touch the developer stack on the `.env` ports.
6. **Container e2e** (Jenkins-built image, deployed container) — release path only; catches packaging/clean-checkout/proxy/volume issues no local tier can. Machine-local runbooks live in `CLAUDE.local.md`.

When to run (applies on any machine):
- **While iterating**: the targeted pytest file(s) + the affected fast spec.
- **Before committing** a substantive change: full pytest + fast tier + lint.
- **Before merging or pushing to `main`**: `make test` green on the exact commit.
- **Container-relevant releases**: additionally tier 6.

## Design invariants (do not violate)

- **Source code wins over everything.** Guidance shapes framing; the LLM's Read/Grep/Glob tool-use supplements; but if any layer contradicts the source file under a page, the source is ground truth.
- **The LLM emits content as text, never writes files.** Every `claude -p` generation subprocess runs with an explicit tool allowlist (`--allowedTools Read Grep Glob`, or `--tools ""` for no-tool calls) and `cwd=<target repo>` — write tools are never in the allowlist. Pages are saved by the orchestrator, not by the LLM.
- **Everything is regenerable.** A wiki is a pure function of (source tree, guidance). Resume = re-POST the same `/api/wiki/generate` body; completed pages on disk are skipped. Per-page `.md` files (not per-job blobs) make resume work at page granularity.
- **`claude-code-subscription` is the only LLM provider.** `wiki_llm.call_llm` raises `ValueError` for anything else. Earlier multi-provider branches were removed because the agentic reverse-reference search only works with Claude Code's tool surface.
- **Never hardcode `"main"` as a default branch.** Branch is resolved once at onboarding and persisted (see `api/branch_resolve.py`); `test_no_hardcoded_branch_constants.py` enforces this.

## Module map

Paths are relative to `api/` unless noted.

**Generation pipeline**:
- `wiki_generator.py` — job orchestrator; Phase 1 (static analysis), Phase 2 (programmatic cross-module callgraph), Phase 3 (structure), Phase 4 (pages).
- `wiki_llm.py` — the `claude -p` subprocess; `deep_generate_page` (multi-round large-tier content pages); Phases 4–6.
- `wiki_analysis.py` — Phase 1 Java classification (controller/service/entity/enum/DTO), callgraph, structure response parser.
- `wiki_orchestrator.py`, `wiki_postprocess.py` (INDEX.md + cross-link backfill), `wiki_markdown.py`, `wiki_fetch.py`, `wiki_storage.py` (cache layout).
- `wiki_prompts/` — all LLM prompt templates, one per round/synthesis pass.
- `wiki_guidance.py` — read/resolve/append per-repo guidance; guidance lives identity-scoped under `~/.prelude/guidance/<repo_type>__<owner>__<repo>__<scope_id>.md` (32 KB cap).

**Job lifecycle / scheduling**:
- `job_store.py` — SQLite-backed store, **sole owner of `jobs.db`**; all public methods async (sync sqlite wrapped in `asyncio.to_thread`). Owns status transitions, idempotency, events.
- `job_executor.py` — asyncio dispatch loop; per-provider LLM lock (no two LLM jobs burn the same quota concurrently); routes `RateLimitError`/`RetryableError`/`CancelledError`; two-phase shutdown with grace window.
- `job_scheduler.py` — periodic loop: re-queue rate-limited jobs, fire cron schedules (drives `croniter` itself).
- `job_model.py` — `PreludeJob`, `JobStatus`, `Priority`, `TriggerType`, transition rules, tz helpers.

**Repository identity, auth, secrets**:
- `branch_resolve.py` — canonical branch-as-identity resolution; fails closed rather than guessing `main`.
- `git_auth.py` — ephemeral HTTPS credential injection via an inline credential helper reading from process env; tokens never written to `.git/config` or visible in `ps`/argv. Used by clone and pull.
- `secret_store.py` — Fernet-encrypted-at-rest credential store; master key from `PRELUDE_SECRET_KEY` / `PRELUDE_SECRET_KEY_FILE`. **Fail-closed:** no key → store unavailable. Replaces plaintext tokens in `jobs.db` params.
- `git_info.py`, `git_log.py` — repo metadata and pull.

**Multi-module generation**:
- `wiki_modules.py` — `discover_modules` / `classify_tier` (skip/small/medium/large by file count) / `plan_module`, plus `generation.yaml` I/O.

**Frontend** (`src/`, Next.js App Router):
- `src/app/[owner]/[repo]/` — repo page, hosts the guidance editor modal and regen flow.
- `src/app/api/` — Next.js server-side proxy routes to the FastAPI backend.
- `src/app/jobs/`, `src/app/schedules/`, `src/app/wiki/` — job/schedule/wiki views.
- `src/utils/backendUrl.ts` — derives backend URL from `window.location` + `NEXT_PUBLIC_BACKEND_PORT`. `next.config.ts` defines rewrites to the backend (contract tested in `test_next_rewrites_contract.py`).

## Generation tiers

The backend derives a per-module tier from source-file count (`wiki_modules.classify_tier`: skip/small/medium/large) and this derivation overrides the request: `large` (15–30 pages; multi-round LLM calls per content page), `medium` (5–10 pages, single-shot), `small` (1–2 pages). A `large` run on a ~2000-file Java module takes hours and can hit subscription rate limits mid-run — that is expected; jobs self-pause and resume, or re-POST the same body to resume manually.

## Evals (benchmark harness)

`evals/` is the config-driven evaluation harness for the skill + wiki
(activation / effectiveness / longitudinal regression). NOT part of any CI or
the release gate; runs only against the LOCAL instance with client telemetry
disabled (usage/FAQ pollution firewall). Sensitive banks/configs/raw runs
live in gitignored `evals/local/`. Read `evals/README.md` +
`evals/METHODOLOGY.md` before touching anything.

```bash
python3 evals/scripts/validate.py --study evals/configs/default.yaml  # zero-LLM self-check
python3 evals/scripts/run.py --study evals/configs/default.yaml       # run a study (resumable)
python3 evals/scripts/analyze.py evals/local/runs/<run-id>            # report from a run
```

# Prelude

**Prelude pre-computes and maintains authoritative, hallucination-resistant *context* about a codebase, and serves it to AI coding agents — context prefill + context management.**

An agent answering questions about a large, unfamiliar codebase guesses. Prelude removes the guessing: it does the expensive, careful reading **once** — an agentic, multi-round pass that produces a structured, cross-referenced, citation-backed corpus of context pages — then keeps that context **current, correct, and branch-scoped** so any agent can *prefill* its window with verified facts instead of retrieving ad-hoc at question time.

- **Context prefill** — an agent syncs the corpus and starts grounded: an index, per-area pages, cross-module dependency graphs, and a `file:line` citation behind each claim.
- **Context management** — the corpus stays **fresh** as code lands (incremental updates), **self-heals** when it drifts from source (nightly verify-and-fix), is **scoped per branch**, and is **pullable in slices** so an agent loads only what its task needs.

The corpus is plain Markdown on disk (a wiki-like format), produced by a FastAPI backend (`api/`, `:8001`) that shells out to the `claude` CLI and `git`, with a Next.js UI (`src/`, `:3000`). All state lives under `~/.prelude/`. The only LLM provider is `claude-code-subscription` (the agentic reverse-reference search relies on Claude Code's Read/Grep/Glob tool surface).

---

## Contents

[Quick start](#quick-start) · [Run with Docker](#run-with-docker) · [Why context, not retrieval](#why-context-not-retrieval) · [Architecture](#architecture) · [How context is built](#how-context-is-built) · [Branch-scoped context & storage](#branch-scoped-context--storage) · [Secrets & git auth](#secrets--git-auth) · [Job system](#job-system--scheduling) · [Keeping context fresh & correct](#keeping-context-fresh--correct) · [Prefilling an agent](#prefilling-an-agent) · [API](#http-api) · [Deployment](#deployment) · [Development](#development) · [Config](#configuration)

---

## Quick start

```bash
cd api && uv sync && cd .. && npm ci --legacy-peer-deps   # one-time
./scripts/start.sh        # start backend (:8001) + frontend (:3000)
./scripts/stop.sh         # SIGTERM backend (in-flight job rescued, resumes next launch)
```

UI at `http://localhost:3000`. Ports come from `.env` / `.env.local` — never hardcode them (and never start the backend on `8000`, the frontend won't reach it). For a specific Claude subscription token, put `CLAUDE_CODE_OAUTH_TOKEN=<token>` in `.env.local`.

Then **onboard a repo from the UI** — enter the repo and branch (and a token for a private repo) and hit Generate. A `large` build runs for hours and may pause at the Claude rate limit; it **auto-resumes** when the quota resets, skipping the pages already on disk. (Programmatic access exists under [HTTP API](#http-api) for integrations.)

## Run with Docker

Everything (both processes, all state) runs in **one container**. The full config — ports, the `prelude-data` named volume, hardening, resource + log-rotation caps, healthcheck, secret env — lives in **`docker-compose.yml`** (+ `.env.docker.example`), so it's one command:

```bash
cp .env.docker.example .env.docker   # set CLAUDE_CODE_OAUTH_TOKEN (+ optional ports, PRELUDE_BIND_ADDR, limits)
docker compose --env-file .env.docker up -d --build
```

Secrets are injected at runtime, never baked. The `prelude-data` volume holds all durable context + state and survives `docker rm`/redeploys. For the Jenkins-host deploy (graceful redeploy, `safe_to_redeploy` gate, secret injection), wire the repo's **`Jenkinsfile`** as a Jenkins "Pipeline from SCM" job — see [Deployment](#deployment).

---

## Why context, not retrieval

The usual way to ground an agent is retrieval at question time (embed the repo, fetch chunks per query). That mixes the *cost of understanding* into every question and surfaces text fragments without structure. Prelude instead pays the understanding cost **once, up front**, and produces *managed* context:

- **Pre-computed & structured** — domain-organized pages with dependency tables, flow diagrams, and **transitive cross-module reference chains** that a single-shot read of one module never reveals.
- **Citation-backed** — pages are generated under a prompt contract to cite `file:line`, so the agent treats the corpus as *orientation* and verifies specifics against live source. Source is ground truth; the corpus is the map.
- **Maintained** — fresh (incremental updates as code changes), self-healing (drift is detected and fixed), and branch-scoped (one branch's context is never confused with another's).
- **Regenerable** — the corpus is a (mostly) pure function of `(source tree, guidance)`; a re-run skips completed pages.

---

## Architecture

```mermaid
flowchart LR
    UI["Browser UI<br/>(:3000)"]
    AG["AI agent<br/>(skill / MCP)"]
    UI & AG --> API["FastAPI backend<br/>(:8001 · api/api.py)"]
    API --> JOBS["Job system · jobs.db<br/>store · executor · scheduler"]
    JOBS --> PIPE["Generation pipeline<br/>generator · llm · orchestrator · analysis"]
    PIPE -->|"per page: claude -p<br/>Read/Grep/Glob · cwd=repo"| CLI["claude CLI"]
    PIPE -->|"clone / pull"| GIT["git"]
    API --> STATE[("~/.prelude/<br/>corpus · jobs.db · clones · key · guidance")]
```

The UI never reaches the backend cross-origin: `next.config.ts` proxies the API routes to `http://127.0.0.1:${NEXT_PUBLIC_BACKEND_PORT}`, so both processes must share a network namespace — which is why Docker runs them in **one container**. The backend has two halves: the **job system** (a SQLite-backed store + an async executor + a cron scheduler) runs all long work; the **generation pipeline** turns source into context. **Claude never writes files** — each `claude -p` runs with `--allowedTools Read Grep Glob` (no Write/Edit), and per-page calls set `cwd=<target repo>` so its tools reach the source; the model only emits text and the orchestrator saves the pages. Only one server may run per data dir (a file lock; bypass with `PRELUDE_DISABLE_SINGLE_INSTANCE=1`).

---

## How context is built

The build shape is chosen by **tier**, computed from the repo's source-file count (`wiki_modules.classify_tier`):

| Tier | Files | Pages | Code analysis | LLM/page |
|---|---|---|---|---|
| small | 5–29 | 1–2 | no | 1 (single-shot) |
| medium | 30–299 | 5–10 | no | 1 (single-shot) |
| large | ≥ 300 | 15–30 | yes | up to 4 (+ optional enhance) |

(A `<5`-file repo onboarded directly is floored to `small`; the `skip` tier only drops tiny *sub-modules*. A dir becomes a module at ≥ 5 source files **or** a build descriptor. The orchestrator handles every repo: a single-module repo is wrapped as one synthetic root, and **≥ 2 modules** nest each module's pages under the parent.)

```mermaid
flowchart LR
    A["clone + analyze<br/>(large: classify + callgraph)"] --> B["structure<br/>1 LLM call"]
    B --> C["generate pages<br/>(per-tier)"] --> D["synthesis<br/>(large)"]
    D --> E["revise<br/>(large)"] --> F["INDEX + cross-links"]
```

**Phases** (the live `JobStatus` runs `FETCHING_REPO → DETERMINING_STRUCTURE → GENERATING_PAGES → COMPLETED`; the multi-module parent goes straight to `GENERATING_PAGES`):

1. **Analyze** *(large only)* — `wiki_analysis.py` classifies Java/Kotlin files (controller/service/entity/repo/DTO/enum/config), extracts packages + REST endpoints, and builds a **callgraph** (Spring injection, cross-package imports, event publish/listen).
2. **Structure** *(1 LLM call)* — the model proposes the page list (and sections, large tier) as `<wiki_structure>` XML; guidance is appended here, so it steers structure.
3. **Pages** — large tier runs **rounds** per page (below); small/medium make one `page_standard.md` call per page.
4. **Synthesis** *(large)* — repo-wide pages: Architecture Overview, API Reference, Business Flows (if a callgraph exists), Data Aggregation Patterns.
5. **Revise** *(large)* — two passes: extract each page's key facts, then rewrite each page knowing its callgraph neighbours' facts (idempotent via a `revised.marker`; a shrink past ~20 % is rejected; synthesis/index pages are skipped).
6. **Post-process** *(no LLM)* — build the `INDEX.md` and backfill cross-links between pages.

**Large-tier rounds** — the headline of the build. `wiki_llm.deep_generate_page` runs, **per page**, up to five rounds (each cached on disk so a resume re-uses earlier rounds; a round only fires when it has input):

| Round | Reads | Produces |
|---|---|---|
| 1 · API & logic | controller + service sources | endpoints, request/response, business logic |
| 2 · data model | entity + DTO + enum sources (agentic: greps for reverse refs) | schema, relationships, transitive aggregation chains |
| 3 · relations *(if callgraph)* | callgraph neighbours | cross-module dependency tables |
| 4 · compose | rounds 1–3 | the **final page markdown** |
| 5 · enhance *(if page < 15 KB & > 5 files)* | the page | fills out a too-thin page |

```mermaid
flowchart TD
    S["page's source files<br/>(classified by package)"] --> R1["Round 1 · API & logic"]
    R1 --> R2["Round 2 · data model<br/>+ greps for reverse references"]
    R2 --> R3["Round 3 · relations<br/>(callgraph neighbours)"]
    R3 --> R4["Round 4 · compose → page.md"]
    R4 -. "page &lt; 15 KB" .-> R5["Round 5 · enhance"]
```

Splitting the work this way is what lets a page document **transitive, cross-module reference chains** (e.g. `A.id → B.aRef → C.bRef`) that a single-shot prompt — seeing only one module's source — never surfaces. Round 2's agentic grep across the whole repo is the key step. (These are the five per-page *rounds*; "Phase 6" above is the separate, later *revise* pass over already-built pages — not a sixth round.)

**Guidance** — per-repo free-text steering, appended to every prompt. Precedence: request `custom_guidance` → stored `~/.prelude/guidance/<type>__<owner>__<repo>.md` → none. Keyed by repo (shared across branches), frozen into the manifest as `guidance_used`, and forwarded to sub-modules.

**Resume** is disk-authoritative: a re-POST reads the manifest and regenerates only pages that are missing, below the per-tier size floor, or unrevised. `force_rebuild` purges the (branch-scoped) output dir first.

---

## Branch-scoped context & storage

Each repo+branch gets its **own** context, identified by a 5-part, branch-aware key (`job_model.make_repo_key`): `{type}__{owner}__{repo}__b-<hex>__{lang}`, where `b-<hex>` = `"b-" + sha256(NFC(branch))[:16]`. **A missing branch raises** — there is no branchless form (it was removed; `parse_repo_key` rejects 4-part keys). The raw branch name isn't recoverable from the hash; it lives in `generation.yaml` for display. So `main`'s context is never confused with `release/7.6`'s — distinct keys, dirs, jobs, and schedules.

```
~/.prelude/
├── wikicache/<key>/          # the context corpus for one repo+branch
│   ├── manifest.json   generation.yaml   pages/*.md
│   ├── modules/<name>/{manifest.json, generation.yaml, pages/*.md}
│   └── rounds/<page_id>/...  per-page round cache
├── clones/<key>/   jobs.db   analytics.db   faq.db   secret.key
├── guidance/<type>__<owner>__<repo>.md   faq_config/<type>__<owner>__<repo>.yaml
```

Module output nests under the parent via a **storage-dir override**: the orchestrator computes a 5-part module key (carrying the parent branch) and maps it to `<parent>/modules/<name>/`; because the sub-job threads the same branch through every storage call, its writes land there rather than in a separate top-level corpus.

`branch_resolve.resolve_canonical_branch` never guesses `main`: it validates an explicit branch when the git source is reachable, resolves the remote/local default otherwise, and **fails closed** if a branch can't be determined. The clone (`wiki_fetch.py`) is shallow and branch-keyed.

---

## Secrets & git auth

- **Encrypted at rest** (`secret_store.py`) — git tokens are Fernet-encrypted in the `repo_secrets` table, keyed by `repo_key`. The key comes from `PRELUDE_SECRET_KEY` → `PRELUDE_SECRET_KEY_FILE` → an auto-generated `~/.prelude/secret.key` (created once, `0600`). Fail-closed: with no key, storage is rejected, never plaintexted. `GET /api/secrets/token` returns only `{stored: bool}`.
- **Ephemeral git injection** (`git_auth.py`) — at clone/pull the token reaches `git` via an inline credential helper reading from process env (`x-access-token`/`oauth2`/`x-token-auth`); never in `.git/config`, a URL, or argv, and scrubbed from errors.

The token entered once at onboarding is reused for the later `STALE_UPDATE` pulls (reloaded from the encrypted store) — private repos stay updatable without re-entry.

---

## Job system & scheduling

All long work runs as jobs in a SQLite store (`docs/JOBS_AND_SCHEDULING.md`); `job_store.py` solely owns `jobs.db`. Three job types: **`GENERATE_WIKI`** (build context), **`STALE_UPDATE`** (refresh changed pages), **`CONFLICT_RECONCILE`** (a global singleton keyed `__global__`, the self-healing job).

- **Executor** (`job_executor.py`) — asyncio dispatch with a **per-provider LLM lock** (no two LLM jobs share quota). Routes `RateLimitError` (→ `RATE_LIMITED` + `retry_at`, after the handler checkpoints resume state), `RetryableError` (→ exponential backoff), `CancelledError`. On startup it **rescues** `RUNNING` rows to `PENDING`, so a crash or redeploy never loses work; two-phase graceful shutdown drains in-flight jobs.
- **Scheduler** (`job_scheduler.py`) — a periodic loop promotes due rate-limited jobs and fires cron schedules (`croniter`), enriching params with `local_path`/`branch` from `generation.yaml`, skipping if an active job exists, and refusing any branchless `STALE_UPDATE`.
- Jobs are **idempotent** on `(job_type, repo_key, params_hash)`: same-params duplicate → existing job (200); different-params active → 409.

---

## Keeping context fresh & correct

This is the *management* half — three self-maintaining loops.

```mermaid
flowchart LR
    commit["source commit"] --> stale["STALE_UPDATE<br/>diff → refresh changed pages"] --> ctx[("context corpus")]
    ctx --> agent["agent reads + verifies<br/>against live source"]
    agent -- "page wrong" --> report["report conflict"] --> auto["Auto Correction<br/>verify at baseline → fix"] --> ctx
    agent -- "questions asked" --> faq["FAQ maintenance<br/>cluster → answer from source → gate"] --> ctx
```

**`STALE_UPDATE`** (`api/jobs/stale_update.py`, usually a daily cron per corpus) keeps it current: branch-drift guard → `git pull` (reusing the stored token — the `git pull ok | token=yes | HEAD a -> b` log is the proof) → diff changed files since the baseline commit → LLM **selector** picks affected pages → **updater** applies edits or a full rewrite (shrink-guarded, error-contained per page) → advance the baseline commit + `git` block.

**Auto Correction** is the `CONFLICT_RECONCILE` schedule (default `30 3 * * *`, toggle at `/api/settings/auto-correction`, on by default). Conflict reports (`POST /api/wiki/conflicts`) are **untrusted hints**. When the job fires (`api/jobs/conflict_reconcile.py`): reclaim stale leases → cheaply dismiss invalid reports (page gone, bad key) → for each survivor, load the **baseline source** and ask the model whether the page actually contradicts it; verdict `fix` edits the page, others dismiss. A genuinely-wrong page is corrected; a bogus report is dismissed.

**Usage-driven FAQ** is the third loop (`FAQ_MAINTENANCE`, default `20 2 * * *`): the corpus grows toward what people *actually ask*. Skill usage reports real questions; the nightly job clusters them (an LLM merge pass with no tools), scores each cluster by decayed asking frequency, and admits the top questions into a bounded served set (≤100 per wiki, two admission routes with an eviction margin so the list can't thrash). Each admitted question gets a **source-only answer**: a read-only `claude` pass over the live clone — never over generated pages, so generated artifacts can't feed on each other — and the answer must survive a **deterministic citation gate** (every `file:line` verified against the commit blob; bare filenames are repaired to unique full paths first; a failed answer stays unpublished and retries on a backoff schedule, then gives up). Published FAQ pages appear in the wiki under `prelude-faq/` with an index the skill reads **first** — a matching FAQ entry answers dramatically faster than an atlas walk (paired A/B: −109 s median on covered questions), and every claim still carries its source citation for verification. A `/faq` dashboard shows served/latent clusters, rankings, and per-repo settings.

---

## Prefilling an agent

Context is meant to be consumed by other agents. The backend exposes a **lookup API** and ships a ready-to-use Claude Code **skill package**.

- `GET /api/wiki/lookup/resolve?repo=&branch=` → 5-part key; `…/list`, `…/list/{key}` (index), `…/page/{key}/{page_id}`, `…/search/{key}?q=`.
- `GET /api/wiki/skill-package/{key}?server_url=` → a ZIP with `SKILL.md`, a pre-filled `config.env`, and `scripts/{sync.sh, report-conflict.sh}`. The skill's loop: **sync** (idempotent, pull-only — *prefill the local context*) → **FAQ index first** (real previously-asked questions with source-verified answers — the fast path) → read index + overview → read task-relevant pages → **verify claims against live source** → optionally **report a conflict**. A repo-unbound **generic** package (`GET /api/wiki/skill-package-generic`) resolves which wiki to use from the agent's own git remote/branch at question time.
- `GET /api/wiki/pages-zip/{key}` → the whole corpus as a ZIP.

---

## HTTP API

All under `api/api.py`; write paths that take a `repo_key` require the 5-part form. (Endpoint names keep the historical `wiki` prefix.)

- **Build / status** — `POST /api/wiki/generate`, `GET /api/wiki/status/{id}`, `DELETE /api/wiki/jobs/{id}`.
- **Cache / projects** — `GET/POST/DELETE /api/wiki_cache` (branch required), `GET /api/processed_projects`.
- **Branch / jobs / schedules** — `POST /api/branch/canonical`; `GET /api/jobs[/{id}[/events]]`, `POST /api/jobs/{id}/{cancel,resume}`, `POST /api/jobs/trigger/{job_type}`; `GET/PUT/DELETE /api/schedules/...`, `GET /api/cron/preview`.
- **Secrets / guidance** — `GET/PUT/DELETE /api/secrets/token`; `GET/POST /api/wiki/guidance`, `POST /api/wiki/guidance/regenerate`.
- **Conflicts / Auto-Correction** — `POST /api/wiki/conflicts`, `GET /api/wiki/conflicts[/summary|/{key}]`, `GET/PUT /api/settings/auto-correction`.
- **Consume / ops** — `…/lookup/*`, `…/skill-package/{key}`, `…/pages-zip/{key}`; `GET /health`, `GET /version` (open), `GET /api/diagnostics` (token-gated: versions, active jobs + `safe_to_redeploy`, conflicts, storage).

---

## Deployment

**One container** (`Dockerfile`, multi-stage: Next standalone → Python venv via `uv` → runtime with Node + `claude` CLI + `git`), both processes under `supervisord` with `tini` as PID 1. Non-root, `cap_drop: ALL`, `no-new-privileges`, resource + log-rotation caps; `HEALTHCHECK` → `/health`. **Single ingress: exactly one published port** — `3000` serves the UI *and* forwards `/api/*` to the backend, which binds loopback-only inside the container (`8001` is never published).

**All durable state on one named volume** at `/home/prelude/.prelude` — it survives `docker rm` + new image, so a redeploy **preserves the context corpus, jobs, schedules, and tokens** (the deploy only attaches the volume; it never creates or deletes it — its lifecycle, backups included, belongs to whoever operates the host; back it up like a database, and never run two containers against one volume). The repo's **`Jenkinsfile`** is the deploy contract, ready to wire as a Jenkins "Pipeline from SCM" job: checkout → build (git SHA baked into the image for `/api/diagnostics`) → **`safe_to_redeploy` gate** (never replaces a container mid-generation unless `FORCE_REDEPLOY`) → **graceful `docker stop -t`** (in-flight jobs are rescued and resume) → run with `--restart unless-stopped` → verify (health, diagnostics through the front port, a live `claude` auth check that treats a temporary rate-limit as non-fatal). It needs one Jenkins credential — `claude-oauth-token` — plus optional `prelude-secret-key` when `INJECT_SECRET_KEY` is set; everything host-specific (image/volume/port/bind/memory) is a job parameter. Egress required: the Anthropic API and your git host. If the build network sits behind a TLS-inspecting firewall, drop the site's root CA into `deploy/certs/` before building (empty by default; the build installs any `.crt` found there).

---

## Development

```bash
make test          # API (pytest) + E2E (playwright)
make test-api      # pytest only  (cd api && uv run pytest)
npm run lint && npm run build
```

Pytest markers: `unit`, `api`, `integration`, `real_llm` (opt out of the disarmed-LLM fixture). The `claude` CLI authenticates from the subprocess's inherited env (`CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY` / keychain); the generation subprocess strips `CLAUDECODE` and `CLAUDE_CODE_SESSION_ID` so it doesn't share the parent session's quota. A `large` build on ~2 000 Java files takes 3–5 hours and reliably hits the subscription rate limit mid-run — the job auto-resumes when the quota resets (it skips the pages already on disk).

---

## Configuration

Ports come from `.env` / `.env.local`. Common runtime env vars (see code for the full set):

| Var | Purpose |
|---|---|
| `PORT` / `NEXT_PUBLIC_BACKEND_PORT` | backend port / port baked into the client bundle (both `8001`) |
| `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY` | LLM auth (resolved by the `claude` CLI) |
| `PRELUDE_SECRET_KEY[_FILE]` | Fernet key for token encryption (else auto-generated on the volume) |
| `PRELUDE_CONFLICT_TOKEN` / `PRELUDE_DIAG_TOKEN` | optional shared tokens; when set they gate `POST /api/wiki/conflicts` / the diagnostics+stats read APIs (open when unset — bind to a trusted network) |
| `PRELUDE_CONFLICT_CRON` | Auto-Correction schedule (default `30 3 * * *`) |
| `TZ` / `PRELUDE_TIMEZONE` | scheduler / cron timezone |
| `PRELUDE_DB_PATH`, `PRELUDE_BIND_ADDR`, `PRELUDE_DISABLE_SINGLE_INSTANCE` | db path / Docker bind interface / disable the single-instance lock |

---

*The corpus is orientation; the source is truth — every page cites the `file:line` it came from so a consuming agent can verify.*

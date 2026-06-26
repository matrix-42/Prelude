# Prelude Dockerization — Design (for review)

> Status: **design only — not yet implemented.** This documents the planned
> containerization of Prelude for a Jenkins-hosted, team-shared deployment, so it
> can be reviewed before any Docker artifacts are written. Twice reviewed by Codex;
> findings folded in.

## Context

Prelude runs today via `scripts/start.sh` (FastAPI backend on `:8001` + Next.js frontend
on `:3000`) directly on a dev machine, with all state under `~/.prelude/`. We want it
running as a Docker container on a Jenkins host so coworkers can use it — without
polluting the Jenkins machine (no host python/node/claude installs, bounded resources,
isolated state), while staying easy to update and easy to debug / status-check.

Decisions (confirmed):
- **LLM auth:** subscription OAuth token (`CLAUDE_CODE_OAUTH_TOKEN`), injected as a secret.
- **Deploy model:** Jenkins builds **and** runs on the same host (no registry).
- **Scope (this branch):** Docker artifacts + this doc only; no `Jenkinsfile` yet.

## Constraints discovered in the code (these drive the design)

- **Loopback coupling.** `next.config.ts` proxies `/api/*` to
  `http://127.0.0.1:${NEXT_PUBLIC_BACKEND_PORT}`, and `test_next_rewrites_contract.py`
  pins `127.0.0.1` (not `localhost`). The Next server must reach the backend on loopback
  → backend + frontend **must share a network namespace** → **single container**.
- **Backend launch contract.** `api/main.py` reads **`PORT` from env** (exits if unset;
  ignores `--port`) and enables uvicorn `reload` + `watchfiles` unless
  **`NODE_ENV=production`**. Both env vars are mandatory in the container.
- **Generation shells out** to the `claude` CLI (`wiki_llm.py`, `cwd=<repo>`) and to
  `git` (`wiki_fetch.py`, `git_info.py`). The runtime image needs **node + the `claude`
  CLI + git**, not just python.
- **State under `~/.prelude/`:** `wikicache/`, `jobs.db` (override `PRELUDE_DB_PATH`),
  `clones/` (shallow, branch-aware), `guidance/`, and the secret key. → one volume.
- **App file-logging is not under the volume.** `logging_config.py` defaults to
  `api/logs/application.log` and **rejects `LOG_FILE_PATH` outside `api/logs`**;
  `setup_logging()` runs at import, so if `/app/api/logs` isn't writable by the non-root
  user the backend **crashes at startup**. → the image must create + chown `/app/api/logs`.
  File logs are image-local; the console handler → `docker logs` is the ops surface.
- **Graceful shutdown.** The backend rescues in-flight jobs on SIGTERM
  (`PRELUDE_SHUTDOWN_GRACE_SECONDS`, default ~15s). Need a PID-1 init + a supervisor that
  forwards SIGTERM and waits longer than the grace.
- `/health` endpoint exists → used for `HEALTHCHECK`.
- **Skill clients + browser WebSocket hit the backend directly.** `report-conflict.sh`
  POSTs `/api/wiki/conflicts` (which has no Next rewrite), and `backendUrl.ts` builds
  browser/WS URLs to `host:${NEXT_PUBLIC_BACKEND_PORT}`. → **publish both `3000` and `8001`.**

## Architecture

**Single image, single container, two processes** (backend + frontend) under
`supervisord`, with `tini` as PID 1. One multi-stage `Dockerfile`; a `docker-compose.yml`
is the build + run + debug surface. Rationale: honors the loopback proxy, simplest for
"build & run on one host", one place for logs/status, trivially extensible later.

### Image — multi-stage `Dockerfile`
1. **`web-build`** (`node:20-bookworm-slim`): `npm ci --legacy-peer-deps` →
   `NEXT_PUBLIC_BACKEND_PORT=8001 npm run build` → `.next/standalone`, `.next/static`, `public`.
2. **`api-deps`** (`python:3.11-slim-bookworm` + `uv`): copy `api/pyproject.toml` + `api/uv.lock`,
   `uv sync --frozen --no-dev --no-install-project` → deps-only venv at `/app/api/.venv`.
3. **`runtime`** (`python:3.11-slim-bookworm`, same base → venv ABI/path stable): install
   `nodejs@20`, `git`, `tini`, `supervisor`, `curl`, `ca-certificates`;
   `npm i -g @anthropic-ai/claude-code@<PINNED-from-smoke-test>`; copy the venv to the same
   path `/app/api/.venv`, the `api/` source, and the Next standalone + static + public;
   create non-root `prelude` (uid 1000, `HOME=/home/prelude`); **create + chown both
   `/home/prelude/.prelude` and `/app/api/logs`**; `VOLUME /home/prelude/.prelude`;
   `EXPOSE 3000 8001`; `HEALTHCHECK` curls `/health`;
   `ENTRYPOINT ["/usr/bin/tini","--","/app/deploy/entrypoint.sh"]`.

### Process management — `deploy/supervisord.conf`
- `[program:backend]` → `api/.venv/bin/python -m api.main` (cwd `/app`), `user=prelude`,
  `environment=PORT="8001",NODE_ENV="production",PRELUDE_SHUTDOWN_GRACE_SECONDS="30"`,
  `stopsignal=TERM`, `stopasgroup=true`, `killasgroup=true`, `stopwaitsecs=45`.
- `[program:frontend]` → `node server.js` (Next standalone), `user=prelude`,
  `environment=PORT="3000",NODE_ENV="production",NEXT_PUBLIC_BACKEND_PORT="8001"`
  (required at **runtime** — `backendUrl.ts` throws at module load, and the standalone
  server routes read it live, not only at build).
- Both: stdout/stderr → container stdout. `supervisorctl status` for per-process status/restart.

### `deploy/entrypoint.sh`
- Ensure `/home/prelude/.prelude` and `/app/api/logs` exist + owned by `prelude`
  (first-run named-volume ownership).
- Log `claude --version`, `git --version`, python/node versions to stdout (debug aid).
- `exec supervisord -c /app/deploy/supervisord.conf`.

### `docker-compose.yml` (build + run on host)
- service `prelude`: `build: .`, `image: prelude:local`, `restart: unless-stopped`.
- **Ports bound to an operator-chosen interface, not wide-open:**
  `["${PRELUDE_BIND_ADDR:-127.0.0.1}:3000:3000", "${PRELUDE_BIND_ADDR:-127.0.0.1}:8001:8001"]`.
- `volumes: ["prelude-data:/home/prelude/.prelude"]` (named; persists across rebuilds).
- `env_file: .env.docker` + secrets passed from Jenkins/host env (`CLAUDE_CODE_OAUTH_TOKEN`,
  `PRELUDE_CONFLICT_TOKEN`, optional `PRELUDE_SECRET_KEY`, `TZ`).
- `healthcheck` curls `/health`.
- **Resource isolation (non-Swarm `docker compose up`):** top-level `mem_limit`, `cpus`,
  `pids_limit`, `ulimits` (NOT `deploy.resources`, which Swarm-only) + `logging` json-file
  rotation (`max-size`, `max-file`) → bounded CPU/mem/PID/disk on the Jenkins host.

### Config / secrets
- `.env.docker.example` (committed): non-secret defaults — `PORT=8001`, `FRONT_PORT=3000`,
  `NEXT_PUBLIC_BACKEND_PORT=8001`, `TZ`/`PRELUDE_TIMEZONE=America/Los_Angeles` (aligns the
  03:30 Auto-Correction cron + midnight rate-limit reset), `PRELUDE_BIND_ADDR=127.0.0.1`,
  secret placeholders.
- Secrets never baked into the image — injected at run:
  - `CLAUDE_CODE_OAUTH_TOKEN` — LLM auth.
  - `PRELUDE_CONFLICT_TOKEN` (recommended on a shared host) — gates `POST /api/wiki/conflicts`;
    the skill helper already sends `X-Prelude-Conflict-Token`.
  - `PRELUDE_SECRET_KEY` — **optional**: `secret_store.py` auto-generates
    `~/.prelude/secret.key` when unset, and it persists in the named volume. Inject a stable
    key for portability, or rely on the volume-persisted one (never wipe the volume).

### Security note (shared Jenkins host)
`:8001` exposes the backend API with `allow_origins=["*"]` and only token-gated conflict
intake. Default published ports to loopback (`PRELUDE_BIND_ADDR`); require firewall/subnet
restriction (or a reverse proxy) before binding to a routable interface; set
`PRELUDE_CONFLICT_TOKEN`.

## Files to add
New: `Dockerfile`, `.dockerignore`, `docker-compose.yml`, `deploy/supervisord.conf`,
`deploy/entrypoint.sh`, `.env.docker.example`, `DOCKER.md` (build/run/update/debug + Jenkins
"build & run on host" steps + teammate skill config). Minimal non-application edit:
`.gitignore` adds `.env.docker`.

## Key risk to retire FIRST
**Headless `claude` auth on Linux is unproven.** The design assumes `claude -p`
authenticates non-interactively with only `CLAUDE_CODE_OAUTH_TOKEN` (no keychain/TTY).
Validate before building the full image:
```
docker run --rm -e CLAUDE_CODE_OAUTH_TOKEN=$TOKEN node:20-bookworm-slim \
  sh -c 'npm i -g @anthropic-ai/claude-code >/dev/null 2>&1 && \
         claude --version && echo hi | claude -p --output-format json --model sonnet'
```
If the token alone doesn't authenticate, fall back to `ANTHROPIC_API_KEY` or mounting
`~/.claude` creds. Pin the exact verified CLI version in the Dockerfile.

## Debuggability / status
- `docker compose ps` + HEALTHCHECK state; `docker compose logs -f` (both processes).
- `docker compose exec prelude supervisorctl status` (per-process up/down/restart).
- `docker compose exec prelude bash` → inspect `~/.prelude/jobs.db`, run `claude --version`, etc.

## Verification (before handing to Jenkins)
0. **Retire the claude-auth risk** (standalone test above).
1. `docker compose build`; `docker run --rm prelude:local sh -lc 'claude --version && git --version && api/.venv/bin/python -V && node -v'`.
2. **Non-root startup smoke** (catches the logs-dir failure before `/health`): `up -d`, backend reaches "Starting … on port 8001" with no `api/logs` permission error; `ps` healthy; `curl :8001/health` → 200; `curl :3000` serves UI.
3. Generate a small wiki for a public repo via the UI → pages land in the volume (proves `claude` + `git` work in-container).
4. Settings → Auto Correction toggle loads + persists.
5. Teammate-style `report-conflict.sh` against `http://<host>:8001` (with token) creates a `wiki_conflicts` row.
6. `docker compose restart` → jobs.db + wikicache + secret.key persist; Auto Correction stays enabled.
7. `docker compose down` → backend logs show graceful job-rescue on SIGTERM.

## Out of scope (separate follow-ups)
- `Jenkinsfile` pipeline (docs-first chosen).
- Registry push/pull (build-on-host chosen).
- Making the Next proxy host configurable for a true 2-container split (not needed here).

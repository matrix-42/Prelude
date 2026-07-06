# Running Prelude in Docker

Prelude ships as **one image running both processes** — the FastAPI backend
(`:8001`) and the Next.js frontend (`:3000`) — under `supervisord` with `tini`
as PID 1. They share a network namespace on purpose: the frontend proxies
`/api` to `http://127.0.0.1:8001` (loopback, pinned in `next.config.ts`).
Generation shells out to the bundled `claude` CLI and `git`. All durable state
lives in one named volume mounted at `/home/prelude/.prelude`
(wiki cache, `jobs.db`, repo clones, `secret.key`).

> Deploying on the Jenkins host? See **DEVOPS.md** for the build/run contract.

## Build & run locally

```bash
cp .env.docker.example .env.docker     # then fill in CLAUDE_CODE_OAUTH_TOKEN (+ tokens)
docker compose --env-file .env.docker up -d --build
```

- The image is built **secret-free**; secrets are injected at runtime via env.
- `--env-file .env.docker` supplies the values compose substitutes into the
  service `environment:` (don't rely on the repo's `.env`, which is the dev app's).
- Ports bind to `PRELUDE_BIND_ADDR` (default `127.0.0.1`) → reachable on the host
  only. UI: <http://127.0.0.1:3000> · API: <http://127.0.0.1:8001>.

## Configuration (`.env.docker`)

| Var | Purpose |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | **Required** — Claude auth for generation |
| `PRELUDE_CONFLICT_TOKEN` | Gates `POST /api/wiki/conflicts` + `/api/diagnostics` (set it on a shared host) |
| `PRELUDE_DIAG_TOKEN` | Optional separate diagnostics token (falls back to `PRELUDE_CONFLICT_TOKEN`) |
| `PRELUDE_SECRET_KEY` | Optional Fernet key for stored git tokens; auto-generated in the volume if unset |
| `TZ` / `PRELUDE_TIMEZONE` | Drives the 03:30 Auto-Correction cron + midnight rate-limit reset |
| `PRELUDE_BIND_ADDR` | Interface for the published ports (`127.0.0.1` default) |
| `PRELUDE_MEM_LIMIT` / `PRELUDE_CPUS` / `PRELUDE_PIDS_LIMIT` | Resource caps |

Internal ports are fixed at **8001 / 3000** (the client bundle bakes the backend
port at build time). To expose differently, change the host side of the `ports:`
mapping, not the container side.

## Updating (add features later)

```bash
git pull
docker compose --env-file .env.docker up -d --build
```

The named volume persists across rebuilds, so `jobs.db`, the wiki cache, and the
generated `secret.key` survive. State is **not** in the image.

## Observability / debugging

On the Jenkins host you have **no shell** — HTTP is your window:

```bash
curl -fsS http://HOST:8001/health                                  # liveness
curl -fsS http://HOST:8001/version                                  # versions (open)
curl -fsS -H "X-Prelude-Diag-Token: $TOKEN" http://HOST:8001/api/diagnostics | jq
```

`/api/diagnostics` reports versions, `claude`/`git` presence, **active jobs +
`safe_to_redeploy`**, Auto-Correction schedule (enabled / last + next run),
conflict counts, and **storage/disk usage** — no secrets, no raw logs. The
in-app **Jobs UI** (`/jobs`) shows generation progress and per-job errors
(including auth / clone failures).

If you *do* have host access (local dev):

```bash
docker compose logs -f                       # both processes (stdout)
docker compose exec prelude supervisorctl status   # per-process up/down/restart
docker compose exec prelude sqlite3 ~/.prelude/jobs.db '.tables'
```

Raw runtime logs go to the container's stdout (`docker logs`), rotated by the
compose `json-file` driver. (An in-app log endpoint is a planned follow-up.)

## Backups

Back up the `prelude-data` volume (it holds `jobs.db` + the wiki cache +
`secret.key`). Never wipe it — wiping loses generated wikis and, if
`PRELUDE_SECRET_KEY` wasn't set explicitly, the key that decrypts stored git
tokens.

## Shutdown

`docker compose down` sends SIGTERM; the backend drains/rescues in-flight jobs
within its grace window (supervisord waits up to 45s) before exit. Avoid
redeploying while a long job is running — check `safe_to_redeploy` first.

## DevOps handoff notes

Written for an operations team running this image WITHOUT shell access to
the host or container. Everything below is reachable over HTTP.

### Which code is running?

`GET /api/diagnostics` → `build.git_sha` (baked at image build via
`--build-arg GIT_SHA=$(git rev-parse HEAD)`; empty means the build skipped
the arg). `GET /version` lists tool versions.

### Health vs diagnostics

- `GET /health` — liveness only; cheap; used by the Docker HEALTHCHECK.
  Deliberately independent of job progress (a 3-5h generation must not make
  the container look unhealthy).
- `GET /api/diagnostics` — token-gated (`PRELUDE_DIAG_TOKEN`); jobs by
  state, scheduler state, conflict counts, per-DB sizes
  (`jobs_db_mb` / `faq_db_mb` / `analytics_db_mb`), disk free, wiki/clone
  counts. A growing DB or shrinking disk shows up here first.

### Single instance

Exactly ONE container per data volume. A second instance fails fast at
startup (~10s) with a clear error; rolling deploys that intentionally
overlap must set `PRELUDE_LOCK_WAIT_SECONDS` to a drain window. The
provided Jenkins pipeline stops the old container BEFORE starting the new
one, so the default applies.

### Corporate TLS interception (`deploy/certs/`)

The image installs any `*.crt` dropped into `deploy/certs/` into the system
trust store at build time. The directory ships EMPTY and the step is a
no-op then. You only need it when the deployment network passes egress
through a TLS-inspecting middlebox (e.g. FortiGate re-signing certificates):
drop the middlebox CA there and rebuild. Verified 2026-07-06: the internal
git host (dops-git106) chains to a public DigiCert CA — no custom CA is
required on the VPN egress path; office-LAN egress may differ, hence the
mechanism stays.

### Data lifecycle

All state lives in the named volume mounted at `/home/prelude/.prelude`:
`jobs.db` (control plane), `faq.db`, `analytics.db`, `wikicache/` (wikis),
`clones/` (checkouts). Retention is automatic (age+cap pruning for events/
audit/terminal conflicts; FAQ GC; analytics expiry). Deleting a wiki from
the UI cascades: cache, schedules, FAQ state, analytics, stored token,
conflicts, and the clone once its last wiki is gone.

# Prelude — DevOps deployment contract

This is what the Jenkins job needs to build and run Prelude on the Jenkins host.
The app owner has **no host access** — the only control surfaces are this repo
and the deploy job — so a few responsibilities live here.

## Topology
- **One container, two processes** (FastAPI `:8001` + Next.js `:3000`) under
  supervisord (tini PID 1). Do **not** split into two containers — the frontend
  proxies to `127.0.0.1:8001` (loopback) and requires a shared netns.
- The Jenkins host is the only network that can reach **Anthropic (Claude)** and
  the **internal GitLab**; the container needs egress to both.

## Build (from the repo, no secrets)
```bash
docker compose build          # or: docker build -t prelude:<TAG> .
```
- Build is **secret-free** — never pass tokens as build args/ENV. The only build
  arg is `NEXT_PUBLIC_BACKEND_PORT=8001` (already defaulted).
- **Tag each build** with the git SHA (e.g. `prelude:<short-sha>`) so rollback is
  possible. "Deploy latest" is fine as the default, but keep the previous tag.

## Run
```bash
docker compose --env-file <generated-env> up -d
# or: docker run -d --name prelude --restart unless-stopped \
#       -e CLAUDE_CODE_OAUTH_TOKEN=... -e PRELUDE_CONFLICT_TOKEN=... -e TZ=America/Los_Angeles \
#       -p 127.0.0.1:3000:3000 -p 127.0.0.1:8001:8001 \
#       -v prelude-data:/home/prelude/.prelude \
#       --security-opt no-new-privileges:true --cap-drop ALL \
#       --memory 6g --cpus 4 --pids-limit 512 prelude:<TAG>
```

### Secrets to inject at runtime (from Jenkins credentials — never in the image)
| Env var | Notes |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | **Required.** Claude subscription token. Store as a Jenkins credential. |
| `PRELUDE_CONFLICT_TOKEN` | Shared token gating `POST /api/wiki/conflicts` + `/api/diagnostics`. Recommended. |
| `PRELUDE_SECRET_KEY` | Optional. If unset, auto-generated and persisted in the volume (keep the volume). |

### Non-secret config (defaults in `docker-compose.yml` / `.env.docker.example`)
`TZ` + `PRELUDE_TIMEZONE` (cron alignment), `PRELUDE_BIND_ADDR` (port interface),
`PRELUDE_MEM_LIMIT` / `PRELUDE_CPUS` / `PRELUDE_PIDS_LIMIT`.

## Ports
Expose **both**: `3000` (team UI) and `8001` (backend API — skills POST
`/api/wiki/conflicts`, browser WebSocket, `/api/diagnostics`). Bind via
`PRELUDE_BIND_ADDR`; only bind a routable interface behind a firewall / trusted
subnet (the API is otherwise unauthenticated; set `PRELUDE_CONFLICT_TOKEN`).

## Persistence & backups
- Named volume **`prelude-data`** → `/home/prelude/.prelude` (`jobs.db`, wiki
  cache, repo clones, `secret.key`). It persists across redeploys.
- Please **back it up** and **never wipe it** (losing `secret.key` breaks stored
  git tokens; losing the cache loses generated wikis).

## Deploy safety (important — no blind redeploys)
A generation job can run **3–5 hours**. Before redeploying, check:
```bash
curl -fsS -H "X-Prelude-Diag-Token: $TOKEN" http://127.0.0.1:8001/api/diagnostics
```
If `"safe_to_redeploy": false` (a job is `running`), **defer the redeploy** or
expect the job to be interrupted (it resumes on next launch, but wastes hours).
The deploy job should gate on this.

## Single instance only
Run **exactly one** container per `prelude-data` volume. The app takes a file
lock and refuses to start a second instance, but don't rely on it — don't run
two.

## Hardening (already in compose; keep if using `docker run`)
- **No Docker socket mount.** Non-root (runs as uid 1000). `no-new-privileges`,
  `cap_drop: ALL`. Resource limits (`mem`/`cpus`/`pids`). Log rotation
  (`json-file`, 20m × 5).

## Logs (please make reachable to the owner)
Both processes log to the container's **stdout** → `docker logs <container>`.
Since the owner has no host access, please surface logs through a standard
channel they can reach (a parametrized Jenkins "show logs" job, or log
forwarding). Health/job state is already available over HTTP (`/health`,
`/version`, `/api/diagnostics`, the `/jobs` UI).

## Rollback
Re-run the previous image tag (`prelude:<prev-sha>`) against the same volume.
Schema is forward-compatible within a release line; if a downgrade ever needs a
volume change, that will be called out in the changelog.

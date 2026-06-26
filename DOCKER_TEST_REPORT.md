# Docker standalone test report

**Subject:** Prelude single-image container (`prelude:local`, built from this repo)
**Date:** 2026-06-26 · **Host:** macOS + Docker Desktop (Docker 28.5.1) · **Image size:** ~1.03 GB
**Scope:** the container in isolation (`docker build` / `docker run`). Jenkins-driven
deploy is covered in `JENKINS_TEST_REPORT.md`.

## Result: PASS (18/18)

| # | Test | Result | Evidence |
|---|---|---|---|
| 1 | Image builds (multi-stage, pinned) | ✅ | node:20, python:3.11, uv 0.5.14, **claude-code 2.1.193** all pinned; `BUILD_EXIT=0` |
| 2 | `claude` headless auth on Linux (token only) | ✅ | `claude -p` in a clean `node:20` container → `{"subtype":"success","result":"pong"}` with only `CLAUDE_CODE_OAUTH_TOKEN` |
| 3 | Container boots (tini→supervisord→2 procs) | ✅ | banner: python 3.11.15, node 20.20.2, claude 2.1.193, git 2.39.5; both procs RUNNING |
| 4 | `/health` (liveness) | ✅ | `{"status":"healthy",...}` 200 |
| 5 | `/version` (open, no secrets) | ✅ | reports app/python/claude/git/node_env/tz |
| 6 | `/api/diagnostics` token gate | ✅ | no token → **403**; `X-Prelude-Diag-Token` → **200** |
| 7 | `/api/diagnostics` payload | ✅ | jobs + `safe_to_redeploy`, auto_correction (TZ-aware `next_run` 03:30-07:00), conflicts, storage/disk |
| 8 | Frontend UI | ✅ | `GET http://…:3000/` → 200 |
| 9 | Timezone applied | ✅ | `TZ=America/Los_Angeles` → schedule times in `-07:00` |
| 10 | `secret.key` auto-generated in volume | ✅ | `/home/prelude/.prelude/secret.key` created (0600) |
| 11 | Single-instance guard | ✅ | 2nd container on same volume logs *"single-instance lock is held by another process; waiting…"* and does not proceed; 1st stays healthy |
| 12 | `supervisorctl status` (in-container debug) | ✅ | `backend RUNNING / frontend RUNNING` (after socket+symlink fix, below) |
| 13 | **End-to-end generation in-container** | ✅ | small-tier on a mounted repo → job `completed` (152s), **3 pages written to the volume** (read repo + real `claude -p` + write) |
| 14 | Persistence across redeploy | ✅ | recreate from a **new image** on the **same volume** → 3 pages + `secret.key` survived |
| 15 | Graceful shutdown | ✅ | `docker stop` → SIGTERM → supervisord drains both → "Application shutdown complete" → **ExitCode 0, OOMKilled false** |
| 16 | **Public GitHub** clone + generation in-container | ✅ | `pallets/itsdangerous` cloned via `git` in-container → **8 pages** written |
| 17 | **Private GitHub** clone with git token | ✅ | `matrix-42/prelude-docker-test` (private) cloned using the token (`secret_store`+`git_auth`) → **3 pages** |
| 18 | Git token encrypted at rest | ✅ | `repo_secrets.value_ct = gAAAAB…` (Fernet, 140 B); **0 plaintext** occurrences of the token in `jobs.db` |
| — | Hardening doesn't break startup | ✅ | ran with `--cap-drop ALL --security-opt no-new-privileges --memory --pids-limit` |

## Issues found during testing → fixed
1. **`next build` failed** on a pre-existing lint error (`'JobType' is defined but never used` in `src/app/schedules/page.tsx`). `next build` runs ESLint and fails on errors. → removed the dead import (also fixes `npm run lint`). Not a bypass.
2. **`supervisorctl` couldn't connect** ("no such file") — the conf had no control socket, and bare `supervisorctl` reads a default config path. → added `[unix_http_server]`/`[supervisorctl]`/`[rpcinterface]` (socket in `/tmp`) **and** symlinked `/etc/supervisord.conf → /app/deploy/supervisord.conf` so bare `supervisorctl status` works.

## GitHub clone tests (public + private)
Beyond the mounted-local-repo test, generation was run against real GitHub repos
to prove in-container `git clone` from a remote (the real deployment clones from
internal GitLab — same code path):
- **Public:** `https://github.com/pallets/itsdangerous` → `git ls-remote` reachable
  from the container, shallow-cloned under `~/.prelude/clones`, generated **8 pages**.
- **Private:** created a throwaway private repo `matrix-42/prelude-docker-test`,
  onboarded it with a GitHub token → the backend stored the token **encrypted**
  (`repo_secrets`, Fernet) and cloned the private repo with it → generated **3 pages**.
  Verified the raw token never appears in `jobs.db` (0 plaintext hits); only the
  `gAAAAB…` ciphertext is stored. (Tested with both the auto-generated `secret.key`
  and an explicit `PRELUDE_SECRET_KEY`.)

## What this proves
The single-container design runs the full stack on Linux with no host-specific setup:
the backend + frontend come up under supervisord, the bundled `claude` CLI authenticates
**headless with only the env token** and generates a wiki end-to-end, all state lands in
the named volume and **survives a redeploy**, shutdown is graceful, and the security
hardening (non-root, dropped caps, no-new-privileges, resource caps) doesn't break it.
Observability is reachable purely over HTTP (`/health`, `/version`, `/api/diagnostics`)
— which matters because the production host has no shell.

## Commands (reproduce)
```bash
# build
docker compose build
# run (alt ports so it doesn't clash with a local dev app)
docker run -d --name prelude-test \
  -e CLAUDE_CODE_OAUTH_TOKEN=$TOKEN -e PRELUDE_DIAG_TOKEN=testdiag -e TZ=America/Los_Angeles \
  -p 127.0.0.1:8101:8001 -p 127.0.0.1:3100:3000 \
  -v prelude-test-data:/home/prelude/.prelude \
  --security-opt no-new-privileges:true --cap-drop ALL --memory 4g --pids-limit 512 \
  prelude:local
curl -fsS localhost:8101/health
curl -fsS -H "X-Prelude-Diag-Token: testdiag" localhost:8101/api/diagnostics | jq
docker exec prelude-test supervisorctl status
```

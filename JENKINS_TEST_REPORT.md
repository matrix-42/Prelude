# Jenkins + Docker deployment test report (DevOps simulation)

**Goal:** prove that a Jenkins job can build the Prelude image from the repo,
**inject the Claude credential**, deploy the container, and verify it — i.e. the
real DevOps flow, using a local Jenkins as a stand-in for the DevOps Jenkins.

**Environment:** Jenkins **2.516.3**, running natively on the host (jobs execute
as user `ning`; workspace `~/.jenkins/workspace/…`). Docker Desktop 28.5.1 on the
same host (matches the "build & run on one host" model). Plugins present:
`workflow-job`, `workflow-cps`, `credentials`, `credentials-binding`,
`plain-credentials`, `git`.

## Result: PASS — `prelude-deploy` build #2 = **SUCCESS**

| Stage | What it did | Result |
|---|---|---|
| Credential | Created Jenkins secret-text credential `claude-oauth-token` = the Claude token | ✅ created (value never printed) |
| Build | `docker build -t prelude:jenkins <repo>` | ✅ image built from the repo |
| Deploy (**credential injection**) | `withCredentials([string(credentialsId:'claude-oauth-token', variable:'CLAUDE_CODE_OAUTH_TOKEN')])` → `docker run -e CLAUDE_CODE_OAUTH_TOKEN …` | ✅ Jenkins logged *"Masking … $CLAUDE_CODE_OAUTH_TOKEN"*; token passed by **name only** (never on the command line / in logs) |
| Verify — health/version | `curl /health`, `/version` | ✅ healthy; claude 2.1.193, python 3.11.15, TZ correct |
| Verify — diagnostics | `curl -H X-Prelude-Diag-Token …/api/diagnostics` | ✅ `safe_to_redeploy:true`, auto_correction `next_run 03:30-07:00`, storage |
| Verify — credential reached container | `docker exec … test -n "$CLAUDE_CODE_OAUTH_TOKEN"` | ✅ `YES` |
| Verify — credential **authenticates** | `docker exec … claude -p` in the deployed container | ✅ `CLAUDE_AUTH_OK -> "result":"pong"` |

### Console evidence (excerpt)
```
[Pipeline] withCredentials
Masking supported pattern matches of $CLAUDE_CODE_OAUTH_TOKEN
+ docker run -d --name prelude-jenkins -e CLAUDE_CODE_OAUTH_TOKEN -e PRELUDE_DIAG_TOKEN=… …
HEALTH:  {"status":"healthy",…}
VERSION: {"app":"1.0.0","claude_cli":"2.1.193 (Claude Code)",…}
CREDENTIAL in container: YES
CREDENTIAL authenticates (claude -p in deployed container):
  CLAUDE_AUTH_OK -> "result":"pong"
Finished: SUCCESS
```

This is the end-to-end proof: **a Jenkins-managed credential is injected into the
container at deploy time, masked in the logs, and the deployed container
authenticates to Claude with it.**

## What had to be solved (relevant for the real Jenkins)
1. **Docker not on Jenkins' PATH.** Jenkins jobs run with a minimal PATH that
   lacks `/usr/local/bin`. → the pipeline prepends it (`withEnv(['PATH+DOCKER=/usr/local/bin'])`).
   The real DevOps job needs `docker` on PATH (or a docker tool/agent).
2. **`config.xml` shell scripts must be wrapped in `CDATA`.** A raw `&` (e.g.
   `2>&1`) breaks Jenkins' XML parse with a `SAXParseException` (this was the cause
   of the initial REST `createItem` 500s).
3. **`jenkins-cli.jar` needs Java 17+.** The host's default `java` was 11; used the
   JDK Jenkins itself runs on (21). (Informational — DevOps already runs Jenkins.)

## How this maps to the real deployment
- The job here built from the **local checkout** (the Docker artifacts aren't pushed
  yet). In production the job step is a `git clone`/checkout of the Prelude repo, then
  the identical `docker build` + `docker run`. Everything else (credential binding,
  ports, volume, hardening flags, verify) is exactly what the real job would do.
- A ready pipeline shape is captured in `DEVOPS.md`; this run validates it works.
- **Deploy-safety:** the same `/api/diagnostics` `safe_to_redeploy` field the job
  curls is what the real deploy job should gate on (don't redeploy mid-generation).

## Caveats / cleanup
- The credential used is the **real Claude token** provided for testing — it's stored
  in this local Jenkins' credential store and was used in test containers. **Rotate it.**
- The GitHub PAT used for the private-repo Docker test was likewise shared in plaintext
  — **rotate it too**; the throwaway private repo `matrix-42/prelude-docker-test` can be deleted.
- Test artifacts created: Jenkins job `prelude-deploy`, credential `claude-oauth-token`,
  container `prelude-jenkins`, volume `prelude-jenkins-data` — all removable.

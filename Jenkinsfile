// Prelude — build + graceful deploy on the Jenkins host (DevOps-ready).
//
// Use as: Jenkins job → "Pipeline script from SCM" → this repo → Jenkinsfile.
// Jenkins clones the repo into the workspace and builds from there, so there
// is NO host-specific path baked anywhere (unlike a hardcoded `docker build
// /Users/...`). Everything host-specific is a PARAMETER or a CREDENTIAL.
//
// Persistence model (README § Deployment): ALL durable state — jobs.db, secret.key,
// wikicache, clones — lives on the Docker NAMED VOLUME `${VOLUME_NAME}`, NOT in
// the image and NOT in the container's writable layer. This pipeline ATTACHES
// the volume (`-v`) but NEVER creates or deletes it: the volume's lifecycle
// (provision / back up / retire) is owned by DevOps, on purpose, so a redeploy
// can never wipe existing wikis. There is deliberately NO `docker volume rm`.
//
// Graceful redeploy: the running container is SIGTERM'd with a grace window
// (`docker stop -t`) so the backend rescues in-flight jobs before it's
// replaced — never a hard `rm -f` kill. A pre-deploy gate refuses to redeploy
// while jobs are active (unless FORCE_REDEPLOY), using /api/diagnostics
// `safe_to_redeploy`.

pipeline {
  agent any

  parameters {
    string(name: 'IMAGE',          defaultValue: 'prelude',        description: 'Image repository name')
    string(name: 'IMAGE_TAG',      defaultValue: 'latest',         description: 'Image tag to build/deploy')
    string(name: 'CONTAINER_NAME', defaultValue: 'prelude',        description: 'Container name')
    string(name: 'VOLUME_NAME',    defaultValue: 'prelude-data',   description: 'Docker NAMED volume for durable state (DevOps-managed; never deleted by this job)')
    string(name: 'BIND_ADDR',      defaultValue: '0.0.0.0',        description: 'Host interface to publish on. 0.0.0.0 = every interface (team access via the host address) — the app has NO login of its own, so use this default only on a host reachable exclusively from the trusted internal network; set 127.0.0.1 to restrict to the host itself.')
    string(name: 'HTTP_PORT',      defaultValue: '3000',           description: 'Host port → container 3000 (UI)')
    string(name: 'MEM_LIMIT',      defaultValue: '6g',             description: 'Container memory cap')
    string(name: 'STOP_GRACE',     defaultValue: '45',             description: 'Seconds to wait for graceful shutdown (must exceed PRELUDE_SHUTDOWN_GRACE_SECONDS)')
    booleanParam(name: 'FORCE_REDEPLOY', defaultValue: false,      description: 'Redeploy even if jobs are in-flight (bypasses the safe_to_redeploy gate)')
    booleanParam(name: 'INJECT_SECRET_KEY', defaultValue: false,   description: 'Inject a STABLE Fernet key from the `prelude-secret-key` Jenkins credential as PRELUDE_SECRET_KEY (recommended for prod — keeps the token-encryption key OFF the data volume and survives a volume reset). If false, the app auto-generates a key on the volume.')
  }

  options {
    timestamps()
    disableConcurrentBuilds()      // never let two deploys race on the same container/volume
  }

  environment {
    // Claude auth is injected from a Jenkins credential — never baked, never in SCM.
    CLAUDE_CODE_OAUTH_TOKEN = credentials('claude-oauth-token')
    PATH                    = "/usr/local/bin:${env.PATH}"   // Jenkins PATH often lacks docker's dir
  }

  stages {
    stage('Checkout') {
      steps { checkout scm }       // clones THIS repo into the workspace; build context = workspace
    }

    stage('Test') {
      // Gate the image on a green suite: lint + typecheck + backend pytest run
      // on the agent BEFORE the image is built, so a red suite means NO image
      // and NO deploy (docs/TESTING_ROADMAP.md, "every Jenkins build" row —
      // "red build = no image = no deploy"). set -eu aborts the stage (hence the
      // whole build) on the first failing check.
      //
      // AGENT ASSUMPTIONS (see report / DEVOPS.md): Node.js 20+ is on the agent
      // (same major the runtime image uses). Python deps use uv — the repo's
      // Python bootstrap, identical to the Dockerfile (which COPYs a pinned uv);
      // if the agent lacks uv it is installed on demand at the same pin. Playwright
      // is intentionally NOT run here (host-stability gated — it lives in the
      // release-gate runner and nightly); this stage is lint + tsc + pytest only.
      steps {
        sh '''
          set -eu
          # Same layout detection as Build: repo root, or vendored under prelude/.
          APP_DIR=.
          [ -f Dockerfile ] || APP_DIR=prelude
          cd "$APP_DIR"

          # --- Frontend: clean install, eslint, strict typecheck ---
          npm ci --legacy-peer-deps
          npm run lint
          npx tsc --noEmit

          # --- Backend: dev deps via uv, then pytest. UV_NATIVE_TLS makes uv use
          # the agent's system trust store for the corporate TLS-inspection CA,
          # mirroring the Dockerfile's api-deps stage. ---
          export UV_NATIVE_TLS=1
          if ! command -v uv >/dev/null 2>&1; then
            echo "uv not on PATH - installing the pinned standalone uv (matches Dockerfile 0.5.14)..."
            curl -LsSf https://astral.sh/uv/0.5.14/install.sh | sh
            export PATH="$HOME/.local/bin:$PATH"
          fi
          cd api
          uv sync --group dev
          uv run pytest -q
        '''
      }
    }

    stage('Build') {
      steps {
        sh '''
          set -eu
          # Build context: the app root. Layout-agnostic — Prelude is either the
          # repo root (its own repo) or vendored under prelude/ (a deploy branch
          # inside a larger repo); detect by where the Dockerfile lives.
          # The browser's backend port is the CONTAINER-INTERNAL port (always
          # 8001), not the host-published port — the Next server proxies /api
          # internally (single ingress). GIT_SHA is baked into the image so
          # /api/diagnostics can answer "which code is running?" without shell
          # access (DevOps handoff).
          APP_DIR=.
          [ -f Dockerfile ] || APP_DIR=prelude
          docker build --build-arg NEXT_PUBLIC_BACKEND_PORT=8001 \
            --build-arg GIT_SHA="$(git rev-parse HEAD 2>/dev/null || echo unknown)" \
            -t "${IMAGE}:${IMAGE_TAG}" "$APP_DIR"
        '''
      }
    }

    stage('Pre-deploy safety gate') {
      steps {
        sh '''
          set -eu
          if docker ps --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
            echo "Existing container running — checking safe_to_redeploy…"
            # Read from the CONTAINER-INTERNAL backend via docker exec — no
            # host API port needed, so this works whether the existing
            # container is the old two-port build or a new single-port one
            # (single-ingress S6 transition-safety).
            DIAG=$(docker exec "${CONTAINER_NAME}" curl -fsS \
                     "http://127.0.0.1:8001/api/diagnostics" || echo '{}')
            echo "$DIAG" | tr ',' '\\n' | grep -iE 'safe_to_redeploy|running|pending|active_total' || true
            if echo "$DIAG" | grep -q '"safe_to_redeploy": *true'; then
              echo "safe_to_redeploy=true → OK to replace."
            elif [ "${FORCE_REDEPLOY}" = "true" ]; then
              echo "safe_to_redeploy=false but FORCE_REDEPLOY=true → proceeding (will SIGTERM in-flight jobs)."
            else
              echo "ABORT: jobs are in-flight (safe_to_redeploy != true). Re-run with FORCE_REDEPLOY=true to override."
              exit 2
            fi
          else
            echo "No existing container — fresh deploy."
          fi
        '''
      }
    }

    stage('Deploy (graceful, credential-injected)') {
      steps {
        script {
          // The whole deploy is one shell. `${SECRET_KEY_OPT:+...}` adds the
          // `-e PRELUDE_SECRET_KEY` flag ONLY when we injected the key; docker
          // then reads its value from the (credential-provided) Jenkins env.
          def deploy = '''
            set -eu
            # Graceful stop FIRST: SIGTERM + grace so the backend rescues
            # in-flight jobs (tini → supervisord → backend). NEVER a hard
            # rm -f on a live container.
            if docker ps --format '{{.Names}}' | grep -qx "${CONTAINER_NAME}"; then
              echo "Gracefully stopping ${CONTAINER_NAME} (grace=${STOP_GRACE}s)…"
              docker stop -t "${STOP_GRACE}" "${CONTAINER_NAME}" || true
            fi
            docker rm -f "${CONTAINER_NAME}" 2>/dev/null || true

            # The named volume is ATTACHED, never created/removed here. Docker
            # auto-creates it on first run; DevOps owns its lifecycle. There is
            # intentionally NO `docker volume rm`.
            docker run -d --name "${CONTAINER_NAME}" \
              --restart unless-stopped \
              -e CLAUDE_CODE_OAUTH_TOKEN \
              ${SECRET_KEY_OPT:+-e PRELUDE_SECRET_KEY} \
              -e TZ="${TZ:-America/Los_Angeles}" \
              -e PRELUDE_BIND_HOST=127.0.0.1 \
              -p "${BIND_ADDR}:${HTTP_PORT}:3000" \
              -v "${VOLUME_NAME}:/home/prelude/.prelude" \
              --log-opt max-size=20m --log-opt max-file=5 \
              --security-opt no-new-privileges:true \
              --cap-drop ALL \
              --memory "${MEM_LIMIT}" \
              --pids-limit 512 \
              "${IMAGE}:${IMAGE_TAG}"
          '''
          if (params.INJECT_SECRET_KEY) {
            withCredentials([string(credentialsId: 'prelude-secret-key', variable: 'PRELUDE_SECRET_KEY')]) {
              withEnv(['SECRET_KEY_OPT=1']) { sh deploy }
            }
          } else {
            sh deploy
          }
        }
      }
    }

    stage('Verify') {
      steps {
        sh '''
          set -eu
          echo "Waiting for backend (container-internal /health)…"
          for i in $(seq 1 40); do
            code=$(docker exec "${CONTAINER_NAME}" curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:8001/health" || true)
            [ "$code" = "200" ] && { echo "healthy"; break; }
            sleep 3
            [ "$i" = "40" ] && { echo "FAILED: backend never became healthy"; docker logs --tail 50 "${CONTAINER_NAME}"; exit 1; }
          done

          # Diagnostics THROUGH THE FRONTEND host port — proves the single
          # ingress forwards /api to the (now loopback-only) backend.
          echo "DIAGNOSTICS (via frontend :${HTTP_PORT}):"
          curl -fsS "http://127.0.0.1:${HTTP_PORT}/api/diagnostics" | tee diagnostics.json; echo

          echo "Backend port is NOT published (single ingress):"
          if curl -s -o /dev/null --max-time 3 "http://127.0.0.1:8001/health"; then
            echo "  WARNING: backend reachable on host :8001 — expected refused"
          else
            echo "  OK: host :8001 refused (backend is loopback-only in-container)"
          fi

          echo "Claude credential authenticates inside the deployed container:"
          docker exec "${CONTAINER_NAME}" sh -lc 'printf "reply with one word: pong" | claude -p --output-format json --model sonnet' > claude_auth.json 2>&1 || true
          if grep -q '"is_error":false' claude_auth.json; then
            echo "  CLAUDE_AUTH_OK"
          elif grep -qE '"api_error_status":429|usage limit|weekly limit|rate.?limit' claude_auth.json; then
            # The credential IS valid — it's just temporarily quota-limited. The
            # deploy itself is fine; generation resumes when the quota resets.
            # Don't fail a good deploy on a transient rate limit.
            echo "  CLAUDE_AUTH_OK (credential valid; currently rate-limited — non-fatal):"; cat claude_auth.json
          else
            echo "  CLAUDE_AUTH_FAILED (genuine auth/credential error)"; cat claude_auth.json; exit 1
          fi

          echo "UI reachable:"
          curl -s -o /dev/null -w '  GET / -> %{http_code}\\n' "http://127.0.0.1:${HTTP_PORT}"
        '''
      }
    }
  }

  post {
    always {
      // Per-deploy ops snapshot for the build record.
      sh 'docker logs --tail 200 "${CONTAINER_NAME}" > container_tail.log 2>&1 || true'
      archiveArtifacts artifacts: 'diagnostics.json,claude_auth.json,container_tail.log', allowEmptyArchive: true, fingerprint: false
    }
  }
}

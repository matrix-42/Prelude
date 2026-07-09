# NOTE: no `# syntax=docker/dockerfile:1` directive on purpose. That directive
# makes BuildKit pull the Dockerfile *frontend* image from Docker Hub over HTTPS
# at the start of every build — which behind a TLS-inspecting firewall (the same
# TLS-inspecting firewall that re-signs github/npm certs) hangs on a cert the Docker daemon
# doesn't trust. This Dockerfile uses only standard instructions (multi-stage,
# COPY --from, ARG/ENV, HEALTHCHECK) supported by BuildKit's built-in frontend,
# so dropping the directive removes that external dependency with no feature loss.
#
# Prelude — single-image deployment (FastAPI backend + Next.js frontend).
# Both processes run in ONE container (under supervisord, tini as PID 1) because
# the frontend proxies /api to http://127.0.0.1:8001 (loopback, pinned in
# next.config.ts) — they must share a network namespace. Generation shells out
# to the `claude` CLI and `git`, so the runtime carries node + claude + git.
# See README.md § Deployment for the deploy contract.

# ---- Stage 1: build the Next.js standalone frontend ----
FROM node:20-bookworm-slim AS web-build
WORKDIR /app
# NEXT_PUBLIC_BACKEND_PORT is baked into the client bundle at BUILD time. The
# container always runs the backend on 8001 (loopback), so it's constant.
ARG NEXT_PUBLIC_BACKEND_PORT=8001
ENV NEXT_PUBLIC_BACKEND_PORT=${NEXT_PUBLIC_BACKEND_PORT} \
    NEXT_TELEMETRY_DISABLED=1 \
    NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt
# Trust corporate TLS-inspection CA before npm fetches over HTTPS — the build
# network is behind the same firewall (see the runtime stage for the full
# rationale). deploy/certs/ is empty on a clean public checkout, so this is a
# no-op there; the env-specific deploy injects the site CA into the build context.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY deploy/certs/ /usr/local/share/ca-certificates/
RUN update-ca-certificates
COPY package.json package-lock.json ./
RUN npm ci --legacy-peer-deps
COPY . .
# Ensure public/ exists even from a clean git checkout (git doesn't track an
# empty dir; public/.gitkeep tracks it, this is belt-and-suspenders). The
# runtime stage does `COPY --from=web-build /app/public`, which fails outright
# if the dir is absent — caught when building from a fresh clone (DevOps path).
RUN mkdir -p public
RUN npm run build   # next.config.ts output:'standalone' -> .next/standalone + .next/static

# ---- Stage 2: resolve Python deps into a venv ----
FROM python:3.11-slim-bookworm AS api-deps
# Pinned uv (copied from its official image — reproducible, no pip bootstrap).
COPY --from=ghcr.io/astral-sh/uv:0.5.14 /uv /bin/uv
WORKDIR /app/api
# Trust corporate TLS-inspection CA before uv fetches deps over HTTPS, and point
# uv at the system trust store (UV_NATIVE_TLS) instead of its bundled webpki
# roots — otherwise uv ignores the installed CA and fails on the re-signed PyPI
# cert. deploy/certs/ is empty on a clean public checkout (no-op there).
ENV UV_NATIVE_TLS=true
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY deploy/certs/ /usr/local/share/ca-certificates/
RUN update-ca-certificates
COPY api/pyproject.toml api/uv.lock ./
# Deps only (no project install); the app runs as a module from /app.
RUN uv sync --frozen --no-dev --no-install-project

# ---- Stage 3: runtime ----
FROM python:3.11-slim-bookworm AS runtime
# Build identity for shell-less deploys (six-point P6): the Jenkins pipeline
# passes --build-arg GIT_SHA=$(git rev-parse HEAD); /api/diagnostics exposes
# it so "which code is running?" is answerable over HTTP alone.
ARG GIT_SHA=""
ENV PYTHONUNBUFFERED=1 \
    NODE_ENV=production \
    HOME=/home/prelude \
    NEXT_TELEMETRY_DISABLED=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt \
    PRELUDE_GIT_SHA=${GIT_SHA}

# Base tools first. Debian apt uses http://deb.debian.org (no TLS), so this
# layer needs no trust anchors — it just makes ca-certificates + curl available.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git tini supervisor gnupg

# Extra trust anchors for corporate / self-hosted TLS interception (e.g. a
# firewall doing SSL deep-inspection re-signs HTTPS with a private root CA that
# public bundles don't carry). This MUST come before any HTTPS fetch below — the
# *build* network is behind the same firewall, so the nodesource setup script
# and `npm install` (and at runtime, `git clone`) all hit the re-signed certs;
# without trusting the CA they fail with "server certificate verification
# failed", which breaks onboarding of every remote repo, public GitHub included.
# Any *.crt dropped into deploy/certs/ is installed into the system trust store
# here, as root, serving both this build and the runtime container. deploy/certs/
# ships empty (just .gitkeep) so a clean public checkout builds unchanged; the
# env-specific deploy injects the site CA into the build context. git/curl use
# the rebuilt bundle natively; NODE_EXTRA_CA_CERTS (set above) extends
# node/npm/`claude` to the same anchors.
COPY deploy/certs/ /usr/local/share/ca-certificates/
RUN update-ca-certificates

# Node 20 (frontend standalone server + the claude CLI) over HTTPS — now trusted.
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && npm install -g @anthropic-ai/claude-code@2.1.193 \
 && apt-get purge -y gnupg && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/* /root/.npm

# Non-root runtime user. The whole container runs as this user; a fresh named
# volume inherits its ownership on first mount, so no root entrypoint chown.
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin prelude

WORKDIR /app
# Python venv (same python:3.11-slim-bookworm base -> ABI + path stable).
COPY --from=api-deps /app/api/.venv /app/api/.venv
# Backend source (run as `python -m api.main` from /app).
COPY api /app/api
# Frontend: standalone server + static + public, assembled under /app/web.
COPY --from=web-build /app/.next/standalone /app/web
COPY --from=web-build /app/.next/static /app/web/.next/static
COPY --from=web-build /app/public /app/web/public
# Process manager + entrypoint.
COPY deploy/supervisord.conf /app/deploy/supervisord.conf
COPY deploy/entrypoint.sh /app/deploy/entrypoint.sh

RUN ln -sf /app/deploy/supervisord.conf /etc/supervisord.conf \
 && chmod +x /app/deploy/entrypoint.sh \
 && mkdir -p /app/api/logs /home/prelude/.prelude \
 && chown -R prelude:prelude /app/api/logs /home/prelude /app/web

USER prelude
EXPOSE 3000
VOLUME ["/home/prelude/.prelude"]

# Liveness only (cheap; independent of job progress so a 3-5h generation is
# never flagged unhealthy). Job/scheduler state lives at /api/diagnostics.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=5 \
  CMD curl -fsS http://127.0.0.1:8001/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/deploy/entrypoint.sh"]

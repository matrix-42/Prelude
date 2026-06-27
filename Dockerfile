# syntax=docker/dockerfile:1
#
# Prelude — single-image deployment (FastAPI backend + Next.js frontend).
# Both processes run in ONE container (under supervisord, tini as PID 1) because
# the frontend proxies /api to http://127.0.0.1:8001 (loopback, pinned in
# next.config.ts) — they must share a network namespace. Generation shells out
# to the `claude` CLI and `git`, so the runtime carries node + claude + git.
# See DOCKER.md (usage) and DEVOPS.md (deploy contract).

# ---- Stage 1: build the Next.js standalone frontend ----
FROM node:20-bookworm-slim AS web-build
WORKDIR /app
# NEXT_PUBLIC_BACKEND_PORT is baked into the client bundle at BUILD time. The
# container always runs the backend on 8001 (loopback), so it's constant.
ARG NEXT_PUBLIC_BACKEND_PORT=8001
ENV NEXT_PUBLIC_BACKEND_PORT=${NEXT_PUBLIC_BACKEND_PORT} \
    NEXT_TELEMETRY_DISABLED=1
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
COPY api/pyproject.toml api/uv.lock ./
# Deps only (no project install); the app runs as a module from /app.
RUN uv sync --frozen --no-dev --no-install-project

# ---- Stage 3: runtime ----
FROM python:3.11-slim-bookworm AS runtime
ENV PYTHONUNBUFFERED=1 \
    NODE_ENV=production \
    HOME=/home/prelude \
    NEXT_TELEMETRY_DISABLED=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false

# System deps: node 20 (frontend standalone server + the claude CLI), git
# (clone/pull), tini (PID 1), supervisor (2-process manager), curl (healthcheck).
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git tini supervisor gnupg \
 && curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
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
EXPOSE 3000 8001
VOLUME ["/home/prelude/.prelude"]

# Liveness only (cheap; independent of job progress so a 3-5h generation is
# never flagged unhealthy). Job/scheduler state lives at /api/diagnostics.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=5 \
  CMD curl -fsS http://127.0.0.1:8001/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/deploy/entrypoint.sh"]

#!/usr/bin/env bash
# Start both Prelude dev services in the background.
# Backend: FastAPI via api/.venv on $PORT.
# Frontend: Next.js dev on $FRONT_PORT.
# Logs:    /tmp/prelude-backend.log, /tmp/prelude-frontend.log
#
# Ports come from .env / .env.local — see .env.example. No literals here.
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# shellcheck source=_load_env.sh
. "$ROOT/scripts/_load_env.sh"

if [ -z "${PORT:-}" ] || [ -z "${FRONT_PORT:-}" ]; then
    echo "[fatal] PORT and FRONT_PORT must be set." >&2
    echo "        Copy .env.example to .env first: cp .env.example .env" >&2
    exit 1
fi

if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
    echo "[backend] CLAUDE_CODE_OAUTH_TOKEN: set"
else
    echo "[backend] CLAUDE_CODE_OAUTH_TOKEN: not set (add to .env.local for dedicated quota)"
fi

if lsof -ti :"$PORT" >/dev/null 2>&1; then
    echo "[backend] already running on $PORT — skip"
else
    echo "[backend] launching on $PORT"
    nohup env CLAUDE_CODE_OAUTH_TOKEN="${CLAUDE_CODE_OAUTH_TOKEN:-}" \
        "$ROOT/api/.venv/bin/python" -m api.main --port "$PORT" \
        > /tmp/prelude-backend.log 2>&1 &
    echo "[backend] pid $!"
fi

if curl -sf -o /dev/null "http://127.0.0.1:$FRONT_PORT/" 2>/dev/null; then
    echo "[frontend] already running on $FRONT_PORT — skip"
elif lsof -ti :"$FRONT_PORT" >/dev/null 2>&1; then
    echo "[frontend] port $FRONT_PORT bound but not serving — killing stale process"
    lsof -ti :"$FRONT_PORT" | xargs kill -9 2>/dev/null || true
    sleep 1
    echo "[frontend] launching on $FRONT_PORT"
    FRONT_PORT="$FRONT_PORT" nohup npm run dev \
        > /tmp/prelude-frontend.log 2>&1 &
    echo "[frontend] pid $!"
else
    echo "[frontend] launching on $FRONT_PORT"
    FRONT_PORT="$FRONT_PORT" nohup npm run dev \
        > /tmp/prelude-frontend.log 2>&1 &
    echo "[frontend] pid $!"
fi

echo "[wait] checking readiness (up to 90s for Next.js cold compile)..."
for _ in $(seq 1 90); do
    if curl -sf -o /dev/null "http://127.0.0.1:$PORT/api/quota" \
       && curl -sf -o /dev/null "http://127.0.0.1:$FRONT_PORT/"; then
        echo "[ok] backend + frontend ready"
        echo "  backend  → http://127.0.0.1:$PORT  (log: /tmp/prelude-backend.log)"
        echo "  frontend → http://127.0.0.1:$FRONT_PORT (log: /tmp/prelude-frontend.log)"
        exit 0
    fi
    sleep 1
done

echo "[warn] services launched but not both responsive after 90s"
echo "  backend  log: /tmp/prelude-backend.log"
echo "  frontend log: /tmp/prelude-frontend.log"
exit 1

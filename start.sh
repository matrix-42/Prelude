#!/bin/bash
# Start Prelude locally (backend + frontend)
# Usage: ./start.sh
#
# Prerequisites:
#   cd api && uv sync    # install Python deps (one-time)
#   npm ci --legacy-peer-deps  # install Node deps (one-time, uses lockfile)

set -e
cd "$(dirname "$0")"

# Load environment variables.
# Convention: .env is the committed-template-friendly default; .env.local is
# the per-machine override (both are gitignored). If both exist, .env is
# loaded first and .env.local layers on top — matches Next.js's own .env
# precedence so the Node + Python halves read the same values.
load_env() {
    [ -f "$1" ] || return 0
    set -a
    # shellcheck disable=SC1090
    . "./$1"
    set +a
}
load_env .env
load_env .env.local

# Ports must come from .env (committed) or .env.local — no defaults in code.
# Fail loud rather than guess; .env is tracked in git for exactly this reason.
if [ -z "${PORT:-}" ] || [ -z "${FRONT_PORT:-}" ]; then
    echo "PORT and FRONT_PORT must be defined in .env (or .env.local)." >&2
    echo "If .env is missing, restore it from .env.example." >&2
    exit 1
fi
# NEXT_PUBLIC_BACKEND_PORT is what the browser + Next.js code read to know
# where FastAPI lives. On a same-host deploy it's always = PORT, so derive
# it from PORT when the user hasn't set it explicitly.
: "${NEXT_PUBLIC_BACKEND_PORT:=$PORT}"
export PORT FRONT_PORT NEXT_PUBLIC_BACKEND_PORT

# Cleanup on exit
cleanup() {
    echo "Shutting down..."
    kill $BACKEND_PID $FRONTEND_PID 2>/dev/null
    wait $BACKEND_PID $FRONTEND_PID 2>/dev/null
    echo "Done."
}
trap cleanup EXIT INT TERM

# Start backend (using venv created by uv)
echo "Starting backend on port ${PORT}..."
api/.venv/bin/python -m api.main --port "${PORT}" &
BACKEND_PID=$!

# Wait for backend to be ready
for i in $(seq 1 30); do
    if curl -s http://localhost:"${PORT}"/health > /dev/null 2>&1; then
        echo "Backend ready."
        break
    fi
    sleep 1
done

# Start frontend (FRONT_PORT is expanded by npm's /bin/sh runner via package.json)
echo "Starting frontend on port ${FRONT_PORT}..."
npm run dev &
FRONTEND_PID=$!

echo ""
echo "Prelude running:"
echo "  Frontend: http://localhost:${FRONT_PORT}"
echo "  Backend:  http://localhost:${PORT}"
echo ""
echo "LLM provider: claude-code-subscription (Claude via CLI subprocess)"
echo ""
echo "Press Ctrl+C to stop."

# Wait for either to exit. `wait -n` needs bash 4.3+, but macOS ships 3.2 as
# /bin/bash; poll both PIDs instead so we stay portable.
while kill -0 "$BACKEND_PID" 2>/dev/null && kill -0 "$FRONTEND_PID" 2>/dev/null; do
    sleep 1
done

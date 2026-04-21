#!/bin/bash
# Start Prelude locally (backend + frontend)
# Usage: ./start.sh
#
# Prerequisites:
#   cd api && uv sync    # install Python deps (one-time)
#   npm ci --legacy-peer-deps  # install Node deps (one-time, uses lockfile)

set -e
cd "$(dirname "$0")"

# Load environment variables
if [ -f .env ]; then
    export $(grep -v '^#' .env | grep -v '^$' | xargs)
fi

# Cleanup on exit
cleanup() {
    echo "Shutting down..."
    kill $BACKEND_PID $FRONTEND_PID 2>/dev/null
    wait $BACKEND_PID $FRONTEND_PID 2>/dev/null
    echo "Done."
}
trap cleanup EXIT INT TERM

# Start backend (using venv created by uv)
echo "Starting backend on port ${PORT:-8001}..."
api/.venv/bin/python -m api.main --port ${PORT:-8001} &
BACKEND_PID=$!

# Wait for backend to be ready
for i in $(seq 1 30); do
    if curl -s http://localhost:${PORT:-8001}/health > /dev/null 2>&1; then
        echo "Backend ready."
        break
    fi
    sleep 1
done

# Start frontend
echo "Starting frontend on port 3000..."
npm run dev &
FRONTEND_PID=$!

echo ""
echo "Prelude running:"
echo "  Frontend: http://localhost:3000"
echo "  Backend:  http://localhost:${PORT:-8001}"
echo ""
echo "LLM provider: claude-code-subscription (Claude via CLI subprocess)"
echo ""
echo "Press Ctrl+C to stop."

# Wait for either to exit. `wait -n` needs bash 4.3+, but macOS ships 3.2 as
# /bin/bash; poll both PIDs instead so we stay portable.
while kill -0 "$BACKEND_PID" 2>/dev/null && kill -0 "$FRONTEND_PID" 2>/dev/null; do
    sleep 1
done

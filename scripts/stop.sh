#!/usr/bin/env bash
# Stop both Prelude dev services. Backend gets SIGTERM (graceful — runs
# the shutdown_clean path so the next launch can resume jobs cleanly).
# Frontend just gets killed; it's stateless.
#
# Ports come from .env / .env.local — see .env.example. No literals here.
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# shellcheck source=_load_env.sh
. "$ROOT/scripts/_load_env.sh"

if [ -z "${PORT:-}" ] || [ -z "${FRONT_PORT:-}" ]; then
    echo "[fatal] PORT and FRONT_PORT must be set." >&2
    echo "        Copy .env.example to .env first: cp .env.example .env" >&2
    exit 1
fi

stop_port() {
    local port=$1
    local label=$2
    local sig=${3:-TERM}
    local pids
    pids=$(lsof -ti :"$port" 2>/dev/null || true)
    if [[ -z "$pids" ]]; then
        echo "[$label] port $port already free"
        return 0
    fi
    echo "[$label] kill -$sig $pids"
    # shellcheck disable=SC2086
    kill "-$sig" $pids 2>/dev/null || true
    for _ in $(seq 1 30); do
        if ! lsof -ti :"$port" >/dev/null 2>&1; then
            echo "[$label] port $port free"
            return 0
        fi
        sleep 1
    done
    echo "[$label] still busy after 30s — escalating to SIGKILL"
    pids=$(lsof -ti :"$port" 2>/dev/null || true)
    [[ -n "$pids" ]] && kill -9 $pids 2>/dev/null || true
}

stop_port "$PORT" backend TERM
stop_port "$FRONT_PORT" frontend TERM

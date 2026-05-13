#!/usr/bin/env bash
# Source-only helper: loads .env and .env.local from project root, in that
# order, so .env.local can override .env. Mirrors Next.js's own precedence
# and the root start.sh loader. After sourcing, callers must check that
# the vars they need are set.
#
# Usage:
#   ROOT="$(cd "$(dirname "$0")/.." && pwd)"
#   . "$ROOT/scripts/_load_env.sh"

_load_env_file() {
    [ -f "$1" ] || return 0
    set -a
    # shellcheck disable=SC1090
    . "$1"
    set +a
}

# BASH_SOURCE[0] is empty when sourced without a path (e.g. from interactive
# shells or tool runners). Fall back to pwd, which works when the caller is
# already in the project root.
if [ -n "${BASH_SOURCE[0]:-}" ]; then
    _PRELUDE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
else
    _PRELUDE_ROOT="$(pwd)"
fi
_load_env_file "$_PRELUDE_ROOT/.env"
_load_env_file "$_PRELUDE_ROOT/.env.local"

# Derive NEXT_PUBLIC_BACKEND_PORT from PORT if unset — same rule as
# root start.sh. Browser + Next.js server code read this env var.
if [ -n "${PORT:-}" ] && [ -z "${NEXT_PUBLIC_BACKEND_PORT:-}" ]; then
    export NEXT_PUBLIC_BACKEND_PORT="$PORT"
fi

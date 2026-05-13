#!/usr/bin/env bash
# Thin wrapper — delegates to scripts/start.sh (the canonical launcher).
exec "$(dirname "$0")/scripts/start.sh" "$@"

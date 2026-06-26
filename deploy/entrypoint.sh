#!/usr/bin/env bash
# Container entrypoint (runs as the non-root `prelude` user, under tini PID 1).
# Ensures the writable dirs exist, prints a one-line environment banner to
# stdout for debugging (visible in `docker logs`), then hands off to supervisord.
set -euo pipefail

PRELUDE_DIR="${HOME}/.prelude"
mkdir -p "$PRELUDE_DIR" /app/api/logs

echo "[entrypoint] starting Prelude"
echo "[entrypoint] python=$(/app/api/.venv/bin/python -c 'import platform;print(platform.python_version())' 2>/dev/null || echo '?') node=$(node -v 2>/dev/null || echo '?')"
echo "[entrypoint] $(claude --version 2>/dev/null || echo 'claude=?') | $(git --version 2>/dev/null || echo 'git=?')"
echo "[entrypoint] data=$PRELUDE_DIR TZ=${TZ:-unset} NODE_ENV=${NODE_ENV:-unset}"
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ] && [ -z "${ANTHROPIC_API_KEY:-}" ]; then
  echo "[entrypoint] WARNING: neither CLAUDE_CODE_OAUTH_TOKEN nor ANTHROPIC_API_KEY is set — wiki generation will fail to authenticate."
fi

exec /usr/bin/supervisord -c /app/deploy/supervisord.conf

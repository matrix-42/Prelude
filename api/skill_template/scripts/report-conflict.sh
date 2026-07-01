#!/usr/bin/env bash
# Best-effort: report a wiki<->source conflict to Prelude. This NEVER fails the
# caller (always exits 0) and is bounded by a short timeout — reporting must not
# block answering the user. See docs/CONFLICT_FEEDBACK_DESIGN.md.
#
# Usage:
#   report-conflict.sh --page <page_id> --claim "<what the wiki says>" \
#       [--source-truth "<what the source shows>"] \
#       [--source-ref "<file:line>"] [--note "<why it matters>"]
#
# Identity is taken from config.env / .sync-state.json (the same resolved key
# sync.sh uses); if no key is available it falls back to PRELUDE_REPO+BRANCH so
# a keyless/universal skill still works. The server re-verifies every report
# against source, so this is a hint, not a command.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SKILL_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
# shellcheck disable=SC1091
[ -f "$SKILL_DIR/config.env" ] && . "$SKILL_DIR/config.env" 2>/dev/null || true
STATE_FILE="$SKILL_DIR/.sync-state.json"

PAGE=""; CLAIM=""; SOURCE_TRUTH=""; SOURCE_REF=""; NOTE=""
while [ $# -gt 0 ]; do
  case "$1" in
    --page)         PAGE="${2:-}"; shift 2 ;;
    --claim)        CLAIM="${2:-}"; shift 2 ;;
    --source-truth) SOURCE_TRUTH="${2:-}"; shift 2 ;;
    --source-ref)   SOURCE_REF="${2:-}"; shift 2 ;;
    --note)         NOTE="${2:-}"; shift 2 ;;
    *)              shift ;;
  esac
done

SRC="${PRELUDE_SOURCE:-http://localhost:8001}"
KEY="${PRELUDE_DEFAULT_KEY:-}"
if [ -z "$KEY" ] && [ -f "$STATE_FILE" ] && command -v python3 >/dev/null 2>&1; then
  KEY="$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('default_key','') or '')" "$STATE_FILE" 2>/dev/null || echo '')"
fi

if [ -z "$PAGE" ] || [ -z "$CLAIM" ]; then
  echo "report-conflict: --page and --claim are required; skipping" >&2; exit 0
fi
if [ -z "$KEY" ] && { [ -z "${PRELUDE_REPO:-}" ] || [ -z "${PRELUDE_BRANCH:-}" ]; }; then
  echo "report-conflict: no wiki key and no PRELUDE_REPO/PRELUDE_BRANCH; skipping" >&2; exit 0
fi
if ! command -v curl >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
  echo "report-conflict: curl/python3 unavailable; skipping" >&2; exit 0
fi

BODY="$(python3 - "$KEY" "${PRELUDE_REPO:-}" "${PRELUDE_BRANCH:-}" "${PRELUDE_SUBFOLDER:-}" "$PAGE" "$CLAIM" "$SOURCE_TRUTH" "$SOURCE_REF" "$NOTE" <<'PY'
import json, sys
key, repo, branch, subfolder, page, claim, truth, ref, note = sys.argv[1:10]
cap = lambda s, n=4000: (s or "")[:n]
body = {"page_id": cap(page, 512), "wiki_claim": cap(claim)}
if key:
    body["key"] = key
elif repo and branch:
    body["repo"], body["branch"] = repo, branch
    # Scope the repo+branch fallback to this subfolder so a whole-repo and a
    # subfolder wiki of the same repo+branch never both match (409). Empty
    # string = whole-repo strict; a value = that subfolder. Always sent
    # (mirrors config.env PRELUDE_SUBFOLDER) so whole-repo skills disambiguate.
    body["subfolder"] = subfolder
if truth: body["source_truth"] = cap(truth)
if ref:   body["source_ref"] = cap(ref, 512)
if note:  body["note"] = cap(note)
print(json.dumps(body))
PY
)" || { echo "report-conflict: failed to build payload; skipping" >&2; exit 0; }

HDR=()
[ -n "${PRELUDE_CONFLICT_TOKEN:-}" ] && HDR=(-H "X-Prelude-Conflict-Token: ${PRELUDE_CONFLICT_TOKEN}")
# Expand HDR safely under `set -u`: a bare "${HDR[@]}" on an EMPTY array aborts
# with "unbound variable" on bash 3.2 (macOS default). The ${arr[@]+...} guard
# expands to nothing when the array is empty and is portable to bash 3.2+.
code="$(curl -sf --max-time 10 -o /dev/null -w '%{http_code}' \
  -X POST "${SRC%/}/api/wiki/conflicts" \
  -H "Content-Type: application/json" ${HDR[@]+"${HDR[@]}"} \
  --data "$BODY" 2>/dev/null || echo 000)"

if [ "$code" = "200" ]; then
  echo "report-conflict: reported conflict for page '$PAGE'"
else
  echo "report-conflict: server returned $code (non-blocking, ignored)" >&2
fi
exit 0

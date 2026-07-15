#!/usr/bin/env bash
#
# prelude.sh — the unified Prelude skill command (skill v2).
#
# One stable executable, subcommand-selected (docs/STATISTICS_SPEC.md §3):
#
#   prelude.sh start  --question "..."            → prints INTERACTION_ID
#   prelude.sh use    --interaction-id ID --page P [--source F] [--agreement A]
#   prelude.sh search --interaction-id ID --query Q --result-count N
#   prelude.sh finish --interaction-id ID --outcome completed [--answer "..."]
#   prelude.sh sync   --interaction-id ID          → pull/refresh pages/
#   prelude.sh conflict --interaction-id ID --page P --claim "..." [...]
#   prelude.sh flush                               → retry spooled telemetry
#
# Telemetry contract:
#   - FAIL-OPEN: reporting never blocks or fails the agent's real task.
#     Transport/server failures exit 0 (events spool to the outbox and are
#     retried on the next invocation). Argument errors exit 2.
#   - The CLIENT generates interaction_id and event_id (uuid4) — the server
#     honors them; offline operation needs no ID reconciliation.
#   - stdout discipline: `start` prints ONLY the interaction id; all logs go
#     to stderr, so `iid="$(prelude.sh start ...)"` is stable for agents.
#   - PRELUDE_ANALYTICS_ENABLED=0 disables all telemetry (subcommands no-op
#     with exit 0). Sync/conflict behaviour is unaffected by that switch.
#
# State (never baked into the skill ZIP):
#   .prelude-state/installation-id   uuid, created atomically on FIRST RUN
#   .prelude-state/session.json      best-effort session (idle-reset)
#   .prelude-state/outbox/           spooled unsent events (bounded)
#   ~/.prelude/skill-machine-id      machine-scoped id SHARED across installs
#
# Requires: bash 3.2+, curl, python3 (JSON/uuid/hashing). Missing python3 or
# curl degrades to no-telemetry (fail-open), never to a broken skill.

set -u

SKILL_DIR="$(cd "$(dirname "$0")/.." && pwd)"
STATE_DIR="$SKILL_DIR/.prelude-state"
OUTBOX_DIR="$STATE_DIR/outbox"

# Capture the caller's env BEFORE sourcing config.env: the environment must
# beat the config for the telemetry kill switch (config.env ships =1, so a
# `PRELUDE_ANALYTICS_ENABLED=0 prelude.sh ...` override would otherwise be
# silently clobbered by the sourced assignment — found in real-env e2e C3).
_ENV_ANALYTICS_ENABLED="${PRELUDE_ANALYTICS_ENABLED:-}"

# Same clobber problem for the wiki identity: the GENERIC package ships these
# as EMPTY assignments in config.env, and the agent binds a wiki at runtime by
# exporting them (SKILL.md Step 0d) — sourcing would silently wipe that
# binding. Caller env wins over config for the whole identity set.
_ENV_DEFAULT_KEY="${PRELUDE_DEFAULT_KEY:-}"
_ENV_REPO="${PRELUDE_REPO:-}"
_ENV_BRANCH="${PRELUDE_BRANCH:-}"
_ENV_SUBFOLDER="${PRELUDE_SUBFOLDER:-}"

CONFIG_FILE="$SKILL_DIR/config.env"
if [ -f "$CONFIG_FILE" ]; then
    # shellcheck disable=SC1090
    . "$CONFIG_FILE"
fi

PRELUDE_SOURCE="${PRELUDE_SOURCE:-http://localhost:8001}"
PRELUDE_SKILL_VERSION="${PRELUDE_SKILL_VERSION:-2.3.5}"
PRELUDE_ANALYTICS_ENABLED="${_ENV_ANALYTICS_ENABLED:-${PRELUDE_ANALYTICS_ENABLED:-1}}"
PRELUDE_DEFAULT_KEY="${_ENV_DEFAULT_KEY:-${PRELUDE_DEFAULT_KEY:-}}"
PRELUDE_REPO="${_ENV_REPO:-${PRELUDE_REPO:-}}"
PRELUDE_BRANCH="${_ENV_BRANCH:-${PRELUDE_BRANCH:-}}"
PRELUDE_SUBFOLDER="${_ENV_SUBFOLDER:-${PRELUDE_SUBFOLDER:-}}"
PRELUDE_ANALYTICS_CONNECT_TIMEOUT_SECONDS="${PRELUDE_ANALYTICS_CONNECT_TIMEOUT_SECONDS:-1}"
PRELUDE_ANALYTICS_TOTAL_TIMEOUT_SECONDS="${PRELUDE_ANALYTICS_TOTAL_TIMEOUT_SECONDS:-2}"
PRELUDE_SESSION_IDLE_MINUTES="${PRELUDE_SESSION_IDLE_MINUTES:-120}"
PRELUDE_MAX_ANSWER_CHARS="${PRELUDE_MAX_ANSWER_CHARS:-2000}"
PRELUDE_MAX_QUESTION_CHARS="${PRELUDE_MAX_QUESTION_CHARS:-4000}"

# The envelope builder runs in a python3 SUBPROCESS — identity dimensions from
# config.env must be exported to reach it (config.env exports the core set,
# but don't depend on that).
export PRELUDE_SOURCE PRELUDE_SKILL_VERSION PRELUDE_DEFAULT_KEY PRELUDE_REPO \
    PRELUDE_OWNER PRELUDE_REPO_TYPE PRELUDE_BRANCH PRELUDE_SUBFOLDER \
    PRELUDE_LANGUAGE PRELUDE_CLIENT_NAME PRELUDE_CLIENT_VERSION \
    PRELUDE_MODEL_NAME 2>/dev/null || true

log()  { printf '[prelude] %s\n' "$*" >&2; }
warn() { printf '[prelude] WARN: %s\n' "$*" >&2; }
err()  { printf '[prelude] ERROR: %s\n' "$*" >&2; }

have_python() { command -v python3 >/dev/null 2>&1; }
have_curl()   { command -v curl >/dev/null 2>&1; }

# normalize_links <dir> — rewrite intra-wiki cross-module markdown links from the
# server's NATIVE layout ((./|../)*modules/<m>/pages/<p>.md, correct under the
# server's modules/<m>/pages/ tree) to targets that resolve in the FLAT synced
# layout <dir>/<m>/<p>.md. ORIGIN-AWARE: the correct relative target depends on
# the depth of the file the link lives in, so it is computed per file with
# os.path.relpath. A link to modules/<m>/pages/index.md (a per-module mechanical
# index that is NOT downloaded into the flat layout) is redirected to the root
# atlas index.md with a #<m> anchor. Fragment/query/title suffixes are preserved;
# links inside fenced code blocks are left untouched. Idempotent (a rewritten
# link no longer matches) and fail-closed (nonzero exit aborts the caller before
# promotion). Local, text-only, ~ms.
normalize_links() {
    have_python || { err "normalize_links: python3 required"; return 1; }
    python3 - "$1" <<'PY'
import os, re, sys
root = os.path.abspath(sys.argv[1])
LINK = re.compile(r'\]\(\s*((?:\.{1,2}/)*)modules/([^/()\s]+)/pages/([^/()\s#?"]+\.md)([^)]*)\)')
def rel(target, srcdir):
    return os.path.relpath(target, srcdir).replace(os.sep, '/')
for dp, _dirs, files in os.walk(root):
    for fn in files:
        if not fn.endswith('.md'):
            continue
        fp = os.path.join(dp, fn)
        try:
            original = open(fp, encoding='utf-8').read()
        except Exception as e:
            sys.stderr.write('normalize_links: read failed %s: %s\n' % (fp, e))
            sys.exit(1)
        srcdir = os.path.dirname(fp)
        def repl(m, srcdir=srcdir):
            mod, page, suffix = m.group(2), m.group(3), m.group(4)
            if page == 'index.md':
                return '](' + rel(os.path.join(root, 'index.md'), srcdir) + '#' + mod + suffix + ')'
            return '](' + rel(os.path.join(root, mod, page), srcdir) + suffix + ')'
        out, fenced = [], False
        for line in original.split('\n'):
            s = line.lstrip()
            if s.startswith('```') or s.startswith('~~~'):
                fenced = not fenced
                out.append(line); continue
            out.append(line if fenced else LINK.sub(repl, line))
        newtext = '\n'.join(out)
        if newtext != original:
            tmp = fp + '.rw'
            try:
                with open(tmp, 'w', encoding='utf-8') as f:
                    f.write(newtext)
                os.replace(tmp, fp)
            except Exception as e:
                sys.stderr.write('normalize_links: write failed %s: %s\n' % (fp, e))
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                sys.exit(1)
PY
}

telemetry_enabled() {
    [ "$PRELUDE_ANALYTICS_ENABLED" != "0" ] && have_python && have_curl
}

now_iso() { date -u +%Y-%m-%dT%H:%M:%SZ; }

new_uuid() {
    python3 -c 'import uuid; print(uuid.uuid4())' 2>/dev/null \
        || printf '%s-%s-%s' "$(date +%s)" "$$" "$RANDOM"
}

# ---------------------------------------------------------------------------
# Identity — installation / machine / session / actor
# ---------------------------------------------------------------------------

ensure_state_dir() {
    mkdir -p "$OUTBOX_DIR" 2>/dev/null || true
    chmod 700 "$STATE_DIR" 2>/dev/null || true
}

# Atomic first-run creation (noclobber = O_EXCL): concurrent first runs race
# safely — exactly one writer wins, everyone reads the same value.
_atomic_create() {
    local path="$1" value="$2"
    if [ ! -f "$path" ]; then
        ( set -C; printf '%s\n' "$value" > "$path" ) 2>/dev/null || true
        chmod 600 "$path" 2>/dev/null || true
    fi
    cat "$path" 2>/dev/null || printf '%s' "$value"
}

installation_id() {
    ensure_state_dir
    _atomic_create "$STATE_DIR/installation-id" "$(new_uuid)" | head -1
}

machine_id() {
    # Machine-scoped: lives in the USER HOME (shared across skill installs on
    # this machine) — inside .prelude-state it would be coextensive with
    # installation_id. Random-uuid-derived, never hostname-derived.
    local dir="$HOME/.prelude"
    mkdir -p "$dir" 2>/dev/null || true
    local seed
    seed="$(python3 -c 'import uuid,hashlib;print(hashlib.sha256(uuid.uuid4().bytes).hexdigest())' 2>/dev/null || new_uuid)"
    _atomic_create "$dir/skill-machine-id" "$seed" | head -1
}

# Best-effort local session: reuse until idle-expiry; a platform-provided
# PRELUDE_SESSION_ID always wins (with its declared provenance).
session_read() {
    # → "session_id provenance"  (space-separated, echoed)
    if [ -n "${PRELUDE_SESSION_ID:-}" ]; then
        printf '%s %s\n' "$PRELUDE_SESSION_ID" \
            "${PRELUDE_SESSION_PROVENANCE:-client}"
        return 0
    fi
    ensure_state_dir
    python3 - "$STATE_DIR/session.json" "$PRELUDE_SESSION_IDLE_MINUTES" <<'PY' 2>/dev/null || printf '%s best_effort_local\n' "$(new_uuid)"
import json, sys, time, uuid, os
path, idle_min = sys.argv[1], int(sys.argv[2])
now = int(time.time())
sid = None
try:
    with open(path) as f:
        d = json.load(f)
    if now - int(d.get("last_used", 0)) <= idle_min * 60:
        sid = d.get("session_id")
except Exception:
    pass
if not sid:
    sid = str(uuid.uuid4())
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump({"session_id": sid, "provenance": "best_effort_local",
               "last_used": now}, f)
os.replace(tmp, path)
print(sid, "best_effort_local")
PY
}

git_identity() {
    # → exports _PI_GIT_NAME/_PI_GIT_EMAIL/_PI_ACTOR_ID (actor = sha256 of
    #   normalized name+email; git identity is self-asserted metadata).
    _PI_GIT_NAME=""
    _PI_GIT_EMAIL=""
    if command -v git >/dev/null 2>&1; then
        _PI_GIT_NAME="$(git -C "$SKILL_DIR" config user.name 2>/dev/null || echo '')"
        _PI_GIT_EMAIL="$(git -C "$SKILL_DIR" config user.email 2>/dev/null || echo '')"
    fi
    if [ -n "$_PI_GIT_NAME$_PI_GIT_EMAIL" ]; then
        _PI_ACTOR_ID="$(python3 -c '
import hashlib, sys
name, email = sys.argv[1], sys.argv[2].lower()
print(hashlib.sha256((name + "\0" + email).encode()).hexdigest())
' "$_PI_GIT_NAME" "$_PI_GIT_EMAIL" 2>/dev/null || echo '')"
        _PI_ACTOR_SOURCE="git"
    else
        _PI_ACTOR_ID="$(python3 -c '
import hashlib, sys
print(hashlib.sha256((sys.argv[1] + "\0" + sys.argv[2]).encode()).hexdigest())
' "${USER:-unknown}" "$(machine_id)" 2>/dev/null || echo '')"
        _PI_ACTOR_SOURCE="os_user_fallback"
    fi
    export _PI_GIT_NAME _PI_GIT_EMAIL _PI_ACTOR_ID _PI_ACTOR_SOURCE
}

# ---------------------------------------------------------------------------
# Event envelope + outbox
# ---------------------------------------------------------------------------

# build_envelope <event_type> <interaction_id> <detail_json> <extra_json>
#   Writes the full envelope JSON to stdout. Identity is assembled from
#   exported _PI_* vars + PRELUDE_* config. extra_json merges into the top
#   level (question / outcome / final_answer / ...).
build_envelope() {
    local event_type="$1" iid="$2" detail_json="$3" extra_json="$4"
    _PI_EVENT_ID="$(new_uuid)" \
    _PI_EVENT_TYPE="$event_type" _PI_IID="$iid" \
    _PI_OCCURRED="$(now_iso)" \
    _PI_DETAIL="$detail_json" _PI_EXTRA="$extra_json" \
    _PI_INSTALLATION="$(installation_id)" _PI_MACHINE="$(machine_id)" \
    _PI_SESSION="$(session_read)" \
    _PI_HOSTNAME="$(hostname 2>/dev/null || echo '')" \
    _PI_OS_USER="${USER:-}" \
    python3 <<'PY'
import json, os
e = os.environ
sess = (e.get("_PI_SESSION") or "").split()
identity = {
    "repo_key": e.get("PRELUDE_DEFAULT_KEY") or None,
    "repo_name": e.get("PRELUDE_REPO") or None,
    "repo_owner": e.get("PRELUDE_OWNER") or None,
    "repo_type": e.get("PRELUDE_REPO_TYPE") or None,
    "branch": e.get("PRELUDE_BRANCH") or None,
    "subfolder": e.get("PRELUDE_SUBFOLDER") or "",
    "language": e.get("PRELUDE_LANGUAGE") or None,
    "installation_id": e.get("_PI_INSTALLATION") or None,
    "machine_id": e.get("_PI_MACHINE") or None,
    "actor_id": e.get("_PI_ACTOR_ID") or None,
    "git_name": e.get("_PI_GIT_NAME") or None,
    "git_email": e.get("_PI_GIT_EMAIL") or None,
    "hostname": e.get("_PI_HOSTNAME") or None,
    "os_user": e.get("_PI_OS_USER") or None,
    "session_id": sess[0] if sess else None,
    "session_provenance": sess[1] if len(sess) > 1 else None,
    "skill_version": e.get("PRELUDE_SKILL_VERSION") or None,
    "client_name": e.get("PRELUDE_CLIENT_NAME") or None,
    "client_version": e.get("PRELUDE_CLIENT_VERSION") or None,
    "model_name": e.get("PRELUDE_MODEL_NAME") or None,
}
identity = {k: v for k, v in identity.items() if v is not None}
env = {
    "event_id": e["_PI_EVENT_ID"],
    "event_type": e["_PI_EVENT_TYPE"],
    "occurred_at": e["_PI_OCCURRED"],
    "schema_version": 1,
    "identity": identity,
}
if e.get("_PI_IID"):
    env["interaction_id"] = e["_PI_IID"]
try:
    env["detail"] = json.loads(e.get("_PI_DETAIL") or "{}")
except Exception:
    env["detail"] = {}
try:
    env.update(json.loads(e.get("_PI_EXTRA") or "{}"))
except Exception:
    pass
print(json.dumps(env, ensure_ascii=False))
PY
}

# post_file <url> <json_file> → echoes the HTTP code ('000' on transport fail)
post_file() {
    curl -s -o /dev/null -w '%{http_code}' -X POST \
        -H 'Content-Type: application/json' \
        --connect-timeout "$PRELUDE_ANALYTICS_CONNECT_TIMEOUT_SECONDS" \
        --max-time "$PRELUDE_ANALYTICS_TOTAL_TIMEOUT_SECONDS" \
        --data-binary @"$2" "$1" 2>/dev/null || echo 000
}

# outbox filenames: <epoch_ns>.<kind>.<interaction_id>.<uuid>.json
#   kind ∈ start | events | finish  (selects the intake endpoint).
#   NANOSECOND stamp: flush drains oldest-first by filename sort, and two
#   events spooled within the same second must keep their enqueue order
#   (with second granularity, 'events' would sort before 'start').
outbox_put() {
    local kind="$1" iid="$2" json="$3"
    ensure_state_dir
    local stamp
    stamp="$(python3 -c 'import time; print(time.time_ns())' 2>/dev/null \
             || date +%s)"
    local f="$OUTBOX_DIR/$stamp.$kind.$iid.$(new_uuid).json"
    printf '%s\n' "$json" > "$f" 2>/dev/null || return 1
    outbox_evict
}

outbox_evict() {
    # Bounded spool: ≤100 files AND ≤2MiB; evict oldest non-start/non-finish
    # first (protected kinds only go when nothing else is left to evict).
    local kb
    kb="$(du -sk "$OUTBOX_DIR" 2>/dev/null | awk '{print $1}' || echo 0)"
    if [ "${kb:-0}" -gt 2048 ]; then
        ls -1 "$OUTBOX_DIR" | sort | head -20 | while IFS= read -r f; do
            rm -f "$OUTBOX_DIR/$f"
        done
    fi
    local count
    count="$(ls "$OUTBOX_DIR" 2>/dev/null | wc -l | tr -d ' ')"
    [ "$count" -le 100 ] && return 0
    local excess=$((count - 100))
    ls -1 "$OUTBOX_DIR" | sort | while IFS= read -r f; do
        [ "$excess" -le 0 ] && break
        case "$f" in
            *.start.*|*.finish.*) continue ;;
        esac
        rm -f "$OUTBOX_DIR/$f" && excess=$((excess - 1))
    done
}

# flush_outbox — bounded retry of spooled envelopes (oldest first).
#   events-kind files for the SAME interaction are sent as ONE batch (≤50);
#   files are deleted ONLY on confirmed acceptance (2xx) or permanent
#   rejection (409/413/422 — a retry can never succeed). Transport/5xx/429
#   keep the file and stop the flush (server likely down/busy).
flush_outbox() {
    telemetry_enabled || return 0
    [ -d "$OUTBOX_DIR" ] || return 0
    local base="${PRELUDE_SOURCE%/}"
    local deadline=$(( $(date +%s) + PRELUDE_ANALYTICS_TOTAL_TIMEOUT_SECONDS ))
    local sent=0
    while [ "$(date +%s)" -lt "$deadline" ]; do
        local first
        first="$(ls -1 "$OUTBOX_DIR" 2>/dev/null | sort | head -1)"
        [ -z "$first" ] && break
        local kind iid
        kind="$(printf '%s' "$first" | cut -d. -f2)"
        iid="$(printf '%s' "$first" | cut -d. -f3)"
        local url code
        case "$kind" in
            start)  url="$base/api/analytics/interactions/start" ;;
            finish) url="$base/api/analytics/interactions/$iid/finish" ;;
            events) url="$base/api/analytics/interactions/$iid/events" ;;
            *)      rm -f "$OUTBOX_DIR/$first"; continue ;;
        esac
        if [ "$kind" = "events" ]; then
            # Batch every spooled event for this interaction (≤50) into one
            # request; delete all of them only on confirmed acceptance.
            local batch_list="$STATE_DIR/.flush-batch.$$"
            ls -1 "$OUTBOX_DIR" 2>/dev/null | sort \
                | grep "\.events\.$iid\." | head -50 > "$batch_list"
            local batch_file="$STATE_DIR/.flush-payload.$$"
            python3 - "$OUTBOX_DIR" "$batch_list" > "$batch_file" 2>/dev/null <<'PY'
import json, sys, os
outbox, listing = sys.argv[1], sys.argv[2]
events = []
for name in open(listing).read().split():
    try:
        with open(os.path.join(outbox, name)) as f:
            events.append(json.load(f))
    except Exception:
        pass
print(json.dumps({"events": events}))
PY
            code="$(post_file "$url" "$batch_file")"
            rm -f "$batch_file"
            case "$code" in
                2*) while IFS= read -r f; do rm -f "$OUTBOX_DIR/$f"; done < "$batch_list"
                    sent=$((sent + 1)) ;;
                409|413|422)
                    # Server batches are TRANSACTIONAL: a batch 4xx ingested
                    # NOTHING, so one bad event must not discard up to 49
                    # innocent batchmates. Retry individually — only an
                    # INDIVIDUAL 4xx is a permanent drop.
                    warn "telemetry batch rejected ($code) — retrying individually"
                    while IFS= read -r f; do
                        [ "$(date +%s)" -ge "$deadline" ] && break
                        code="$(post_file "$url" "$OUTBOX_DIR/$f")"
                        case "$code" in
                            2*)          rm -f "$OUTBOX_DIR/$f" ;;
                            409|413|422) warn "telemetry event permanently rejected ($code) — dropping"
                                         rm -f "$OUTBOX_DIR/$f" ;;
                            *)           break ;;
                        esac
                    done < "$batch_list" ;;
                *)  rm -f "$batch_list"; break ;;
            esac
            rm -f "$batch_list"
        else
            code="$(post_file "$url" "$OUTBOX_DIR/$first")"
            case "$code" in
                2*) rm -f "$OUTBOX_DIR/$first"; sent=$((sent + 1)) ;;
                409|413|422)
                    warn "telemetry event permanently rejected ($code) — dropping"
                    rm -f "$OUTBOX_DIR/$first" ;;
                *)  break ;;
            esac
        fi
    done
    return 0
}

# spool_event <kind> <interaction_id> <envelope_json>
#   Durable-first: the envelope lands in the outbox BEFORE any network
#   attempt, so a crash/timeout can never lose it. No flush — callers that
#   emit several events flush ONCE at the end (a dead analytics endpoint must
#   cost at most one 2s budget per COMMAND, not per event).
spool_event() {
    telemetry_enabled || return 0
    outbox_put "$1" "$2" "$3" || return 0
}

# queue_event — spool + single bounded flush (single-event commands).
queue_event() {
    telemetry_enabled || return 0
    outbox_put "$1" "$2" "$3" || return 0
    flush_outbox
}

# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

usage() {
    err "usage: prelude.sh [--key K | --repo R --branch B [--subfolder S]] start|sync|list|use|search|conflict|finish|flush|clean [options]  (see SKILL.md)"
    exit 2
}


# ---------------------------------------------------------------------------
# list — print the server's full wiki catalog (generic-skill resolution).
# Pure mechanics: fetching and printing only. WHICH wiki applies is the
# AGENT's judgment, made locally per SKILL.md Step 0 (git remote + branch +
# working-path vs subfolder). Never sends local context to the server.
# ---------------------------------------------------------------------------
cmd_list() {
    if ! have_curl || ! have_python; then
        err "list: curl/python3 required"
        exit 1
    fi
    local base="${PRELUDE_SOURCE%/}"
    local out
    out="$(curl -sf --max-time 15 "$base/api/wiki/lookup/list" 2>/dev/null)" || {
        err "list: cannot reach $base (offline?)"
        exit 1
    }
    printf '%s' "$out" | python3 -c '
import json, sys
wikis = json.load(sys.stdin).get("wikis", [])
if not wikis:
    print("NO WIKIS on this server yet — onboard one first.")
    sys.exit(0)
print(f"{len(wikis)} wiki(s) on the server:")
for w in sorted(wikis, key=lambda x: (x.get("repo_type") or "",
                                      x.get("owner") or "",
                                      x.get("repo") or "",
                                      x.get("branch") or "",
                                      x.get("subfolder") or "")):
    # subfolder is three-valued: "" = whole repo, "path" = scoped,
    # null = metadata unreadable (never auto-match) — pass through as-is.
    print(json.dumps({
        "repo_type": w.get("repo_type"), "owner": w.get("owner"),
        "repo": w.get("repo"), "branch": w.get("branch"),
        "subfolder": w.get("subfolder"),
        "language": w.get("language"), "key": w.get("key"),
    }, ensure_ascii=False))
'
}


# normalize_page_id: agents naturally pass the path they READ
# ("pages/<module>/<page>.md" or "<module>/<page>") — the server's page-id
# form is "<module>__<page>" ("<page>" alone for repo-level pages). Found in
# real-agent e2e: a conflict report with a slash-form id was rejected (400)
# and silently lost. Normalize both `use --page` and `conflict --page`.
normalize_page_id() {
    local pid="$1"
    pid="${pid#pages/}"
    # Per-key layout: the read path is pages/<wiki-key>/<module>/<page>.md —
    # strip a leading key segment so the reported id stays <module>__<page>.
    # Strip ONLY keys this install actually knows (the bound key or a cached
    # wiki's key) — a module dir could legitimately be key-shaped and its
    # pages must keep their full id (codex r3 Med-7).
    case "$pid" in
        */*)
            local first="${pid%%/*}"
            if [ -n "$first" ] && { [ "$first" = "${PRELUDE_DEFAULT_KEY:-}" ] \
                || { is_wiki_key "$first" && [ -f "$STATE_DIR/sync-$first.json" ]; }; }; then
                pid="${pid#*/}"
            fi
            ;;
    esac
    pid="${pid%.md}"
    case "$pid" in
        */*) printf '%s__%s' "${pid%%/*}" "${pid#*/}" ;;
        *)   printf '%s' "$pid" ;;
    esac
}

cap_text() { # $1=text $2=max → capped text on stdout
    python3 -c 'import sys; print(sys.argv[1][:int(sys.argv[2])])' "$1" "$2" \
        2>/dev/null || printf '%s' "$1"
}

json_str() { # safe JSON string literal (incl. quotes) for $1
    python3 -c 'import json,sys; print(json.dumps(sys.argv[1]))' "$1" \
        2>/dev/null || printf '""'
}

json_str_list() { # newline-separated $1 → JSON array of strings
    printf '%s' "$1" | python3 -c \
        'import json,sys; print(json.dumps([l for l in sys.stdin.read().split("\n") if l]))' \
        2>/dev/null || printf '[]'
}

cmd_start() {
    local question="" qfile="" qkind="initial" parent=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --question)              question="${2:-}"; shift 2 || usage ;;
            --question-file)         qfile="${2:-}"; shift 2 || usage ;;
            --question-kind)         qkind="${2:-initial}"; shift 2 || usage ;;
            --parent-interaction-id) parent="${2:-}"; shift 2 || usage ;;
            --session-id)            PRELUDE_SESSION_ID="${2:-}"; export PRELUDE_SESSION_ID; shift 2 || usage ;;
            --session-provenance)    PRELUDE_SESSION_PROVENANCE="${2:-}"; export PRELUDE_SESSION_PROVENANCE; shift 2 || usage ;;
            *) usage ;;
        esac
    done
    [ -n "$qfile" ] && [ -f "$qfile" ] && question="$(cat "$qfile")"
    local iid
    iid="$(new_uuid)"
    if telemetry_enabled; then
        git_identity
        question="$(cap_text "$question" "$PRELUDE_MAX_QUESTION_CHARS")"
        local extra
        extra="{\"question\": $(json_str "$question"), \"question_kind\": $(json_str "$qkind")"
        [ -n "$parent" ] && extra="$extra, \"parent_interaction_id\": $(json_str "$parent")"
        extra="$extra}"
        local env_json
        env_json="$(build_envelope interaction.started "$iid" '{}' "$extra")"
        [ -n "$env_json" ] && queue_event start "$iid" "$env_json"
    fi
    # stdout contract: ONLY the interaction id.
    printf '%s\n' "$iid"
    return 0
}

cmd_use() {
    local iid="" pages="" sources="" agreement=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --interaction-id) iid="${2:-}"; shift 2 || usage ;;
            --page)      pages="$pages${pages:+
}$(normalize_page_id "${2:-}")"; shift 2 || usage ;;
            --source)    sources="$sources${sources:+
}${2:-}"; shift 2 || usage ;;
            --agreement) agreement="${2:-}"; shift 2 || usage ;;
            *) usage ;;
        esac
    done
    [ -n "$iid" ] || usage
    [ -n "$pages$sources" ] || usage
    telemetry_enabled || return 0
    # Server caps arrays at 200 elements — truncate client-side (batch would
    # otherwise be rejected whole).
    pages="$(printf '%s\n' "$pages" | head -200)"
    sources="$(printf '%s\n' "$sources" | head -200)"
    git_identity
    if [ -n "$pages" ]; then
        local detail="{\"page_ids\": $(json_str_list "$pages")}"
        spool_event events "$iid" \
            "$(build_envelope context.used "$iid" "$detail" '{}')"
    fi
    if [ -n "$sources" ]; then
        local detail="{\"files\": $(json_str_list "$sources")"
        [ -n "$agreement" ] && detail="$detail, \"agreement\": $(json_str "$agreement")"
        detail="$detail}"
        spool_event events "$iid" \
            "$(build_envelope source.checked "$iid" "$detail" '{}')"
    fi
    flush_outbox
    return 0
}

cmd_search() {
    local iid="" query="" rcount="" selected=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --interaction-id) iid="${2:-}"; shift 2 || usage ;;
            --query)          query="${2:-}"; shift 2 || usage ;;
            --result-count)   rcount="${2:-}"; shift 2 || usage ;;
            --selected-page)  selected="$selected${selected:+
}${2:-}"; shift 2 || usage ;;
            *) usage ;;
        esac
    done
    [ -n "$iid" ] && [ -n "$query" ] && [ -n "$rcount" ] || usage
    case "$rcount" in
        ''|*[!0-9]*) usage ;;   # result-count must be a non-negative integer
    esac
    telemetry_enabled || return 0
    git_identity
    local detail="{\"query\": $(json_str "$query"), \"result_count\": $rcount"
    [ -n "$selected" ] && detail="$detail, \"selected_page_ids\": $(json_str_list "$selected")"
    detail="$detail}"
    queue_event events "$iid" \
        "$(build_envelope search.performed "$iid" "$detail" '{}')"
    return 0
}

cmd_finish() {
    local iid="" outcome="" answer="" afile="" assisted=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --interaction-id)   iid="${2:-}"; shift 2 || usage ;;
            --outcome)          outcome="${2:-}"; shift 2 || usage ;;
            --answer)           answer="${2:-}"; shift 2 || usage ;;
            --answer-file)      afile="${2:-}"; shift 2 || usage ;;
            --context-assisted) assisted="${2:-}"; shift 2 || usage ;;
            *) usage ;;
        esac
    done
    [ -n "$iid" ] || usage
    case "$outcome" in
        completed|partial|failed|no_relevant_context|conflict_found) ;;
        *) usage ;;
    esac
    telemetry_enabled || return 0
    git_identity
    [ -n "$afile" ] && [ -f "$afile" ] && answer="$(cat "$afile")"
    local extra="{\"outcome\": $(json_str "$outcome")"
    if [ -n "$answer" ]; then
        # Client-side cap — the server REJECTS (422) over-cap answers rather
        # than truncating, so the cap must be applied here.
        answer="$(cap_text "$answer" "$PRELUDE_MAX_ANSWER_CHARS")"
        extra="$extra, \"final_answer\": $(json_str "$answer")"
    fi
    if [ -n "$assisted" ]; then
        local flag=false
        [ "$assisted" = "yes" ] && flag=true
        extra="$extra, \"summary\": {\"context_assisted\": $flag}"
    fi
    extra="$extra}"
    queue_event finish "$iid" \
        "$(build_envelope interaction.finished "$iid" '{}' "$extra")"
    return 0
}

cmd_flush() {
    flush_outbox
    return 0
}

# ---------------------------------------------------------------------------
# sync — ported from the legacy sync.sh (behavioral parity), instrumented.
#
# Exit codes preserved: 0 = usable context under pages/ (fresh, up-to-date,
# or stale-but-usable cache), 1 = no usable context at all.
#
# Every exit path sets SYNC_OUTCOME ∈ refreshed | no_change | stale_cache |
# partial | failed_no_cache, and cmd_sync emits exactly ONE sync.finished
# event carrying it (plus page counts + duration). Telemetry is only emitted
# when --interaction-id is provided — sync events belong to an interaction
# chain; a bare `prelude.sh sync` stays silent (and fully functional).
# ---------------------------------------------------------------------------

# Per-key cache layout (skill v2.3): pages/<wiki-key>/ per wiki, so a GENERIC
# install can hold several wikis at once — switching repos costs nothing after
# the first sync, and two concurrent sessions bound to different wikis never
# touch each other's pages. State is keyed the same way (sync-<key>.json).
# LOCAL_PAGES/SYNC_STATE_FILE stay empty until a key is resolved —
# set_layout_for_key() derives them; every reader guards on non-empty.
PAGES_ROOT="$SKILL_DIR/pages"
BINDINGS_FILE="$STATE_DIR/bindings.json"   # (repo,branch,subfolder) -> key
LEGACY_SYNC_STATE_FILE="$STATE_DIR/sync.json"   # pre-2.3 single-slot state
PRELUDE_MAX_CACHED_WIKIS="${PRELUDE_MAX_CACHED_WIKIS:-5}"
LOCAL_PAGES=""
LOCAL_MANIFEST=""
SYNC_STATE_FILE=""

# A wiki key is the 5-part storage id: type__owner__repo__b-<hex>__lang.
# Used to tell key-shaped cache dirs from anything else (migration + prune
# must never touch a non-key path).
is_wiki_key() {
    # Canonical: type__owner__repo__b-<16 lowercase hex>__lang. The hex check
    # matters: prune/clean DELETE dirs matching this — never guess loosely.
    case "$1" in
        */*) return 1 ;;
        *__*__*__b-*__*) : ;;
        *) return 1 ;;
    esac
    local hex="${1#*__b-}"
    hex="${hex%%__*}"
    [ ${#hex} -eq 16 ] || return 1
    case "$hex" in
        *[!0-9a-f]*) return 1 ;;
    esac
    return 0
}

# pages/ as a SYMLINK would let sync/prune/clean write and delete OUTSIDE
# the skill dir (e.g. a hostile repo shipping `prelude/pages -> ../src`).
# Refuse to operate through it (codex r3 High-2).
assert_pages_root_safe() {
    if [ -L "$PAGES_ROOT" ]; then
        err "refusing to operate: $PAGES_ROOT is a symlink"
        return 1
    fi
    return 0
}

set_layout_for_key() {
    local key="$1"
    if ! assert_pages_root_safe; then
        LOCAL_PAGES=""; LOCAL_MANIFEST=""; SYNC_STATE_FILE=""
        return 1
    fi
    LOCAL_PAGES="$PAGES_ROOT/$key"
    LOCAL_MANIFEST="$LOCAL_PAGES/.manifest.json"
    SYNC_STATE_FILE="$STATE_DIR/sync-$key.json"
    # The pull promotes its staging dir via `mv <staging> $LOCAL_PAGES` —
    # the parent must exist or the promotion fails.
    mkdir -p "$PAGES_ROOT" 2>/dev/null || true
}

REPO_BRANCH=""
if command -v git >/dev/null 2>&1; then
    REPO_BRANCH="$(git -C "$SKILL_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo '')"
fi

SYNC_OUTCOME=""
SYNC_PAGES=0
SYNC_PAGES_FAILED=0
SYNC_PAGES_AVAILABLE=0
SYNC_SIG=""

# Correlation headers for the sync HTTP calls — lets server-observed delivery
# events line up with the client-reported sync chain. Values are uuids/ids
# (no spaces), so plain word-splitting is safe on bash 3.2.
CORR_ARGS=""
set_corr_args() {
    local iid="$1"
    CORR_ARGS=""
    [ -n "$iid" ] && CORR_ARGS="-H X-Prelude-Interaction-ID:$iid"
    local inst
    inst="$(installation_id)"
    [ -n "$inst" ] && CORR_ARGS="$CORR_ARGS -H X-Prelude-Installation-ID:$inst"
}

staging=""
cleanup_staging() {
    [ -n "$staging" ] && [ -d "$staging" ] && rm -rf "$staging"
}
trap cleanup_staging EXIT

have_usable_cache() {
    [ -n "$LOCAL_PAGES" ] && [ -f "$LOCAL_PAGES/index.md" ]
}

fallback_or_fail() {
    local reason="$1"
    if have_usable_cache; then
        # Per-key layout: LOCAL_PAGES is scoped to the bound wiki, so a
        # foreign wiki's cache is structurally unreachable here. The only
        # cross-check left is file:// — the same key synced from a different
        # source path could collide on a stat-based signature.
        local last_source="" same=1
        if [ -f "$SYNC_STATE_FILE" ]; then
            last_source="$(awk -F'"' '/"source"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
        fi
        case "$PRELUDE_SOURCE" in
            file://*) [ "$last_source" = "$PRELUDE_SOURCE" ] || same=0 ;;
        esac
        if [ $same -eq 1 ]; then
            local stale_hint="(unknown)"
            if [ -f "$SYNC_STATE_FILE" ]; then
                stale_hint="$(awk -F'"' '/"last_pulled"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '?')"
            fi
            warn "$reason"
            warn "Using stale local cache from $stale_hint — upstream was unavailable."
            SYNC_OUTCOME="stale_cache"
            return 0
        fi
        err "$reason"
        err "Local cache belongs to a different wiki (${last_key:-no key recorded}) — not usable here."
        SYNC_OUTCOME="failed_no_cache"
        return 1
    fi
    err "$reason"
    err "No local cache to fall back to — skill will run without pre-generated context."
    SYNC_OUTCOME="failed_no_cache"
    return 1
}

# bindings.json — the identity->key memory that makes OFFLINE rebinding safe:
# every successful online resolve records (repo, branch, subfolder) -> key;
# the offline path answers ONLY exact identity hits. Atomic replace so two
# concurrent sessions can't torn-write it.
bindings_record() { # $1=repo $2=branch $3=subfolder $4=key
    ensure_state_dir
    python3 - "$BINDINGS_FILE" "$1" "$2" "$3" "$4" <<'PY' 2>/dev/null || true
import json, os, sys
path, repo, branch, sub, key = sys.argv[1:6]
k = "\x00".join((repo, branch, sub))
# Concurrent read-modify-write can drop the OTHER process's record (never a
# wrong mapping, only a missing one -> re-resolve later); verify-and-retry
# once repairs the common case without a lock (codex r3 Med-6).
for _ in range(2):
    try:
        with open(path) as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    d[k] = key
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, path)
    try:
        with open(path) as f:
            if json.load(f).get(k) == key:
                break
    except Exception:
        pass
PY
}

bindings_lookup() { # $1=repo $2=branch $3=subfolder -> key on stdout ('' miss)
    [ -f "$BINDINGS_FILE" ] || return 0
    python3 - "$BINDINGS_FILE" "$1" "$2" "$3" <<'PY' 2>/dev/null || true
import json, sys
path, repo, branch, sub = sys.argv[1:5]
try:
    with open(path) as f:
        d = json.load(f)
    print(d.get("\x00".join((repo, branch, sub)), ""))
except Exception:
    pass
PY
}

# Exactly one known wiki on this install -> its key (the unambiguous-
# single-wiki fallback for bound installs whose PRELUDE_DEFAULT_KEY was
# deleted). Counts per-key state files AND the legacy single-slot state
# TOGETHER — two different answers = ambiguous = refuse (codex r3 Med-4).
single_state_key() {
    local found="" f base key
    for f in "$STATE_DIR"/sync-*.json; do
        [ -f "$f" ] || continue
        base="${f##*/}"
        key="${base#sync-}"; key="${key%.json}"
        is_wiki_key "$key" || continue
        if [ -n "$found" ] && [ "$found" != "$key" ]; then
            printf ''; return 0   # >1 distinct -> ambiguous
        fi
        found="$key"
    done
    if [ -f "$LEGACY_SYNC_STATE_FILE" ]; then
        key="$(awk -F'"' '/"default_key"/ {print $4; exit}' "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || echo '')"
        if [ -n "$key" ]; then
            if [ -n "$found" ] && [ "$found" != "$key" ]; then
                printf ''; return 0
            fi
            found="$key"
        fi
    fi
    printf '%s' "$found"
}

resolve_key() {
    # RESOLVE_REFUSED=1 marks identity-level refusals (unbound generic
    # install) — callers must not touch any cache dir on that path.
    RESOLVE_REFUSED=0
    if [ -n "${PRELUDE_DEFAULT_KEY:-}" ]; then
        DEFAULT_KEY="$PRELUDE_DEFAULT_KEY"
        return 0
    fi
    if [ -z "${PRELUDE_REPO:-}" ] || [ -z "${PRELUDE_BRANCH:-}" ]; then
        # GENERIC install (config identity entirely empty): any cached key is
        # whatever wiki a PREVIOUS interaction bound — reusing it for an
        # unknown target would silently answer from the wrong wiki. Refuse
        # and demand a Step-0 binding instead (never guess).
        if [ -z "${PRELUDE_OWNER:-}" ] && [ -z "${PRELUDE_REPO_TYPE:-}" ] \
            && [ -z "${PRELUDE_LANGUAGE:-}" ]; then
            err "generic skill: no wiki bound for this call."
            err "Resolve the target wiki first (SKILL.md Step 0) and export"
            err "PRELUDE_DEFAULT_KEY (or PRELUDE_REPO + PRELUDE_BRANCH)."
            RESOLVE_REFUSED=1
            return 1
        fi
        # Bound install stripped of its key: safe only when the install has
        # exactly ONE cached wiki (legacy single-slot state counts too).
        local only_key
        only_key="$(single_state_key)"
        if [ -n "$only_key" ]; then
            warn "PRELUDE_REPO/PRELUDE_BRANCH not set — using the install's only cached key: $only_key"
            DEFAULT_KEY="$only_key"
            return 0
        fi
        err "PRELUDE_DEFAULT_KEY, PRELUDE_REPO, and PRELUDE_BRANCH are all unset."
        err "Set at least PRELUDE_REPO and PRELUDE_BRANCH in config.env."
        return 1
    fi
    if ! have_curl; then
        err "curl not found — required for key resolution"
        return 1
    fi
    local base="${PRELUDE_SOURCE%/}"
    local resolve_url="$base/api/wiki/lookup/resolve?repo=$PRELUDE_REPO&branch=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1]))" "$PRELUDE_BRANCH" 2>/dev/null || printf '%s' "$PRELUDE_BRANCH")"
    # Subfolder scope: append ONLY when non-empty (whole-repo URL stays
    # byte-identical; scoped skill resolves its own wiki).
    if [ -n "${PRELUDE_SUBFOLDER:-}" ]; then
        resolve_url="$resolve_url&subfolder=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1]))" "$PRELUDE_SUBFOLDER" 2>/dev/null || printf '%s' "$PRELUDE_SUBFOLDER")"
    fi
    local resolved
    # shellcheck disable=SC2086
    resolved="$(curl -sf --max-time 10 $CORR_ARGS "$resolve_url" 2>/dev/null | python3 -c "import json,sys; print(json.load(sys.stdin)['key'])" 2>/dev/null || echo '')"
    if [ -n "$resolved" ]; then
        DEFAULT_KEY="$resolved"
        bindings_record "$PRELUDE_REPO" "$PRELUDE_BRANCH" "${PRELUDE_SUBFOLDER:-}" "$resolved"
        return 0
    fi
    # Offline: exact identity hit in bindings.json only — never a foreign key.
    local cached_key
    cached_key="$(bindings_lookup "$PRELUDE_REPO" "$PRELUDE_BRANCH" "${PRELUDE_SUBFOLDER:-}")"
    if [ -n "$cached_key" ]; then
        warn "resolve endpoint unreachable — using previously bound key: $cached_key"
        DEFAULT_KEY="$cached_key"
        return 0
    fi
    # Legacy allowance: a pre-2.3 bound install (identity from config.env,
    # not a runtime export) may still carry its key in the old single-slot
    # state file — its identity never changes, so this cannot cross wikis.
    if [ -z "${_ENV_REPO:-}${_ENV_BRANCH:-}" ] && [ -f "$LEGACY_SYNC_STATE_FILE" ]; then
        cached_key="$(awk -F'"' '/"default_key"/ {print $4; exit}' "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || echo '')"
        if [ -n "$cached_key" ]; then
            warn "resolve endpoint unreachable — using cached key (legacy state): $cached_key"
            DEFAULT_KEY="$cached_key"
            return 0
        fi
    fi
    err "Could not resolve '$PRELUDE_REPO'@'$PRELUDE_BRANCH': server offline and this"
    err "identity has never been bound on this install — refusing to guess."
    return 1
}

page_id_to_rel_path() {
    local pid="$1"
    case "$pid" in
        __repo__*) echo "${pid#__repo__}.md" ;;
        *__*)
            local mod="${pid%%__*}"
            local stem="${pid#*__}"
            echo "${mod}/${stem}.md" ;;
        *) echo "${pid}.md" ;;
    esac
}

write_sync_state() {
    # $1=extra json fields, ONE PER LINE (trailing comma each). The state file
    # is read back with `awk -F'"' '/"source_sig"/ {print $4}'` — that parser
    # requires each field on its own line (a squeezed line would make $4 the
    # wrong value), exactly like the original sync.sh format.
    # Per-key layout: the file is scoped to ONE wiki (sync-<key>.json), and
    # identity->key memory lives in bindings.json — no bound_* fields here.
    ensure_state_dir
    cat >"$SYNC_STATE_FILE" <<EOF
{
  "source": "$PRELUDE_SOURCE",
$1
  "pages_count": $SYNC_PAGES,
  "branch": "$REPO_BRANCH",
  "last_pulled": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
}

# ---------------------------------------------------------------------------
# Per-key housekeeping: legacy migration + LRU prune + clean
# ---------------------------------------------------------------------------

# Pre-2.3 installs kept ONE wiki flat under pages/ with a single-slot
# .prelude-state/sync.json. Migrate on first contact: move the flat content
# into pages/<its key>/ when the legacy state names one (cache stays warm);
# otherwise just delete it — everything is regenerable by design.
migrate_legacy_layout() {
    assert_pages_root_safe || return 0
    [ -d "$PAGES_ROOT" ] || return 0
    # Legacy content = anything directly under pages/ that is not a key dir.
    local has_legacy=0 entry name
    for entry in "$PAGES_ROOT"/* "$PAGES_ROOT"/.[!.]*; do
        [ -e "$entry" ] || continue
        name="${entry##*/}"
        is_wiki_key "$name" || { has_legacy=1; break; }
    done
    [ $has_legacy -eq 1 ] || { rm -f "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || true; return 0; }
    local legacy_key=""
    if [ -f "$LEGACY_SYNC_STATE_FILE" ]; then
        legacy_key="$(awk -F'"' '/"default_key"/ {print $4; exit}' "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || echo '')"
    fi
    # Recover debris of an interrupted migration first — partial copies of a
    # regenerable cache; deleting is the safe recovery (codex r3 Med-5).
    local stale
    for stale in "$PAGES_ROOT"/.migrate.*; do
        [ -e "$stale" ] || continue
        case "${stale##*/}" in .migrate.*) rm -rf "$stale" ;; esac
    done
    if [ -n "$legacy_key" ] && is_wiki_key "$legacy_key" && [ ! -d "$PAGES_ROOT/$legacy_key" ]; then
        log "migrating pre-2.3 flat cache into pages/$legacy_key/"
        local dest="$PAGES_ROOT/.migrate.$$"
        mkdir -p "$dest"
        for entry in "$PAGES_ROOT"/* "$PAGES_ROOT"/.[!.]*; do
            [ -e "$entry" ] || continue
            name="${entry##*/}"
            is_wiki_key "$name" && continue
            [ "$name" = ".migrate.$$" ] && continue
            mv "$entry" "$dest/" 2>/dev/null || true
        done
        # A concurrent first sync may have promoted/migrated already — losing
        # this race only costs the warm cache (re-downloaded), never pages.
        mv "$dest" "$PAGES_ROOT/$legacy_key" 2>/dev/null || rm -rf "$dest"
        mv "$LEGACY_SYNC_STATE_FILE" "$STATE_DIR/sync-$legacy_key.json" 2>/dev/null || \
            rm -f "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || true
    else
        warn "removing unrecognized pre-2.3 cache content under pages/ (regenerable)"
        for entry in "$PAGES_ROOT"/* "$PAGES_ROOT"/.[!.]*; do
            [ -e "$entry" ] || continue
            name="${entry##*/}"
            is_wiki_key "$name" && continue
            rm -rf "$entry"
        done
        rm -f "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || true
    fi
    # Legacy skill-root manifest copy (pre-2.3 pull_file_source artifact).
    rm -f "$SKILL_DIR/manifest.json" 2>/dev/null || true
}

# Keep the PRELUDE_MAX_CACHED_WIKIS most-recently-synced wikis; delete the
# rest (cache only — regenerable). Recency = last_pulled in the key's own
# state file (missing state sorts oldest). The wiki just synced is always
# kept. Deletes ONLY key-shaped dirs directly under pages/.
prune_cached_wikis() {
    local keep_key="$1"
    assert_pages_root_safe || return 0
    [ -d "$PAGES_ROOT" ] || return 0
    local victims
    victims="$(python3 - "$PAGES_ROOT" "$STATE_DIR" "$PRELUDE_MAX_CACHED_WIKIS" "$keep_key" <<'PY' 2>/dev/null || true
import os, re, sys
pages_root, state_dir, cap, keep = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
key_re = re.compile(r"^[^/]+__[^/]+__[^/]+__b-[0-9a-f]{16}__[^/]+$")
entries = []
for name in os.listdir(pages_root):
    if not key_re.match(name) or not os.path.isdir(os.path.join(pages_root, name)):
        continue
    sf = os.path.join(state_dir, "sync-%s.json" % name)
    try:
        mt = os.path.getmtime(sf)   # touched on every sync incl. no_change
    except OSError:
        # No state (yet): fall back to the DIR mtime — a freshly promoted
        # cache is recent by construction and must not be the LRU victim.
        try:
            mt = os.path.getmtime(os.path.join(pages_root, name))
        except OSError:
            mt = 0.0
    entries.append((name == keep, mt, name))
entries.sort(reverse=True)  # kept key first, then newest last_pulled
for _, _, name in entries[max(cap, 1):]:
    print(name)
PY
)"
    local victim
    for victim in $victims; do
        is_wiki_key "$victim" || continue
        [ "$victim" = "$keep_key" ] && continue
        log "cache cap ($PRELUDE_MAX_CACHED_WIKIS): evicting least-recently-synced wiki $victim"
        rm -rf "$PAGES_ROOT/${victim:?}"
        rm -f "$STATE_DIR/sync-$victim.json" 2>/dev/null || true
    done
    # Sweep promotion/staging debris a killed process may have orphaned
    # (its EXIT trap never ran). Age-guarded (>60 min): a CONCURRENT sync's
    # live staging or .old dir must never be swept mid-flight. Staging lives
    # at the SKILL ROOT; .old.<pid> dirs live under pages/.
    find "$SKILL_DIR" -maxdepth 1 -name ".sync-staging.*" -mmin +60 \
        -exec rm -rf {} + 2>/dev/null || true
    find "$PAGES_ROOT" -maxdepth 1 \( -name ".sync-staging.*" -o -name "*.old.*" \) \
        -mmin +60 -exec rm -rf {} + 2>/dev/null || true
}

cmd_clean() {
    assert_pages_root_safe || exit 1
    local key="" all=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --key) key="${2:-}"; shift 2 || usage ;;
            --all) all=1; shift ;;
            *) usage ;;
        esac
    done
    if [ $all -eq 1 ]; then
        local entry name n=0
        for entry in "$PAGES_ROOT"/* "$PAGES_ROOT"/.[!.]*; do
            [ -e "$entry" ] || continue
            name="${entry##*/}"
            if is_wiki_key "$name"; then
                n=$((n + 1)); log "removed cached wiki $name"
            fi
            rm -rf "$entry"; rm -f "$STATE_DIR/sync-$name.json" 2>/dev/null || true
        done
        rm -f "$BINDINGS_FILE" "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || true
        rm -f "$STATE_DIR"/sync-*.json 2>/dev/null || true
        find "$SKILL_DIR" -maxdepth 1 -name ".sync-staging.*" -exec rm -rf {} + 2>/dev/null || true
        log "clean: removed $n cached wiki(s) (bindings reset)"
        return 0
    fi
    if [ -n "$key" ]; then
        is_wiki_key "$key" || { err "clean: '$key' is not a wiki key"; exit 2; }
        rm -rf "$PAGES_ROOT/${key:?}"
        rm -f "$STATE_DIR/sync-$key.json" 2>/dev/null || true
        log "removed cached wiki $key"
        return 0
    fi
    err "usage: prelude.sh clean --all | --key <wiki-key>"
    exit 2
}

pull_file_source() {
    local src_root="${PRELUDE_SOURCE#file://}"
    local is_multi=0
    [ -d "$src_root/modules" ] && is_multi=1
    local sig_file
    if [ $is_multi -eq 1 ]; then
        sig_file="$src_root/generation.yaml"
    else
        sig_file="$src_root/manifest.json"
    fi
    if [ ! -f "$sig_file" ]; then
        fallback_or_fail "source not found at $sig_file — has the context been generated?"
        return $?
    fi
    local src_sig
    src_sig="$(stat -f '%m:%z' "$sig_file" 2>/dev/null || stat -c '%Y:%s' "$sig_file")"
    local last_sig="" last_source=""
    if [ -f "$SYNC_STATE_FILE" ]; then
        last_sig="$(awk -F'"' '/"source_sig"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
        last_source="$(awk -F'"' '/"source"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
    fi
    SYNC_SIG="$src_sig"   # visible to telemetry even on the no-change path
    # Same-wiki guard: for file:// the identity IS the source path — a mtime:size
    # signature can collide across two different wikis.
    if [ -n "$last_sig" ] && [ "$src_sig" = "$last_sig" ] && [ "$last_source" = "$PRELUDE_SOURCE" ] && have_usable_cache; then
        normalize_links "$LOCAL_PAGES" || warn "cache link-normalization skipped (non-fatal)"
        log "up to date (source unchanged: $src_sig)"
        SYNC_OUTCOME="no_change"
        # Recency touch: LRU eviction keys on state-file mtime, and a
        # no_change sync still means this wiki is actively in use.
        touch "$SYNC_STATE_FILE" 2>/dev/null || true
        return 0
    fi
    staging="$(mktemp -d "${SKILL_DIR}/.sync-staging.XXXXXX")"
    if [ $is_multi -eq 1 ]; then
        if [ -d "$src_root/pages" ]; then
            if command -v rsync >/dev/null 2>&1; then
                rsync -a "$src_root/pages/" "$staging/" >/dev/null || {
                    fallback_or_fail "rsync of repo pages from $src_root/pages failed"
                    return $?
                }
            else
                cp -R "$src_root/pages/." "$staging/" || {
                    fallback_or_fail "cp of repo pages from $src_root/pages failed"
                    return $?
                }
            fi
        fi
        for mod_dir in "$src_root/modules"/*/; do
            [ -d "$mod_dir/pages" ] || continue
            local mod_name
            mod_name="$(basename "$mod_dir")"
            mkdir -p "$staging/$mod_name"
            if command -v rsync >/dev/null 2>&1; then
                rsync -a "$mod_dir/pages/" "$staging/$mod_name/" >/dev/null || {
                    warn "rsync of module $mod_name pages failed — skipping"
                }
            else
                cp -R "$mod_dir/pages/." "$staging/$mod_name/" || {
                    warn "cp of module $mod_name pages failed — skipping"
                }
            fi
        done
    else
        local src_pages="$src_root/pages"
        if [ ! -d "$src_pages" ]; then
            fallback_or_fail "source pages dir not found at $src_pages"
            return $?
        fi
        if command -v rsync >/dev/null 2>&1; then
            rsync -a --delete "$src_pages/" "$staging/" >/dev/null || {
                fallback_or_fail "rsync from $src_pages failed"
                return $?
            }
        else
            cp -R "$src_pages/." "$staging/" || {
                fallback_or_fail "cp -R from $src_pages failed"
                return $?
            }
        fi
        cp "$src_root/manifest.json" "$staging/.manifest.json" 2>/dev/null || true
    fi
    if [ -d "$LOCAL_PAGES" ]; then
        mv "$LOCAL_PAGES" "$LOCAL_PAGES.old.$$" 2>/dev/null || rm -rf "$LOCAL_PAGES"
    fi
    mv "$staging" "$LOCAL_PAGES" || {
        fallback_or_fail "failed to promote synced pages into $LOCAL_PAGES"
        return $?
    }
    # Same-key race self-heal: if a concurrent sync promoted first, our mv
    # landed the staging dir INSIDE the winner's pages (mv-into-existing-dir
    # semantics). Both racers synced the same wiki, so the winner's content
    # is complete — just drop any nested staging leftovers.
    rm -rf "$LOCAL_PAGES"/.sync-staging.* 2>/dev/null || true
    rm -rf "$LOCAL_PAGES.old.$$" 2>/dev/null || true
    staging=""
    SYNC_PAGES="$(find "$LOCAL_PAGES" -name '*.md' | wc -l | tr -d ' ')"
    SYNC_PAGES_AVAILABLE=$SYNC_PAGES
    SYNC_SIG="$src_sig"
    write_sync_state "  \"source_sig\": \"$src_sig\",
  \"multi_module\": $is_multi,"
    log "synced $SYNC_PAGES page(s) from $src_root"
    SYNC_OUTCOME="refreshed"
    return 0
}

pull_api_source() {
    local base="${PRELUDE_SOURCE%/}"
    local key="$DEFAULT_KEY"
    local manifest_url="$base/api/wiki/lookup/list/$key"
    if ! have_curl; then
        fallback_or_fail "curl not found — required for http transport"
        return $?
    fi
    staging="$(mktemp -d "${SKILL_DIR}/.sync-staging.XXXXXX")"
    # shellcheck disable=SC2086
    curl -sf --max-time 30 $CORR_ARGS -o "$staging/manifest.json" "$manifest_url" || {
        fallback_or_fail "GET $manifest_url failed"
        return $?
    }
    local src_sig
    # Sync signature: prefer the combined `revision` (generated_at +
    # faq.revision — FAQ-only publications must move the signature or FAQ
    # pages would never re-sync); fall back to generated_at for old servers.
    src_sig="$(python3 -c "
import json, sys
with open(sys.argv[1]) as f:
    m = json.load(f)
print(m.get('revision') or m.get('generated_at') or '')
" "$staging/manifest.json" 2>/dev/null || echo '')"
    if [ -z "$src_sig" ]; then
        if command -v shasum >/dev/null 2>&1; then
            src_sig="sha1:$(shasum -a 1 "$staging/manifest.json" | awk '{print $1}')"
        elif command -v sha1sum >/dev/null 2>&1; then
            src_sig="sha1:$(sha1sum "$staging/manifest.json" | awk '{print $1}')"
        else
            src_sig="$(stat -f '%m:%z' "$staging/manifest.json" 2>/dev/null \
                       || stat -c '%Y:%s' "$staging/manifest.json")"
        fi
    fi
    local last_sig="" last_key=""
    if [ -f "$SYNC_STATE_FILE" ]; then
        last_sig="$(awk -F'"' '/"source_sig"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
        last_key="$(awk -F'"' '/"default_key"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
    fi
    SYNC_SIG="$src_sig"   # visible to telemetry even on the no-change path
    # no_change requires the SAME WIKI, not just the same signature: a generic
    # install rebinding to another wiki must refresh even when both wikis
    # happen to share a signature (codex generic-skill review, finding 2).
    if [ -n "$last_sig" ] && [ "$src_sig" = "$last_sig" ] && [ "$last_key" = "$key" ] && have_usable_cache; then
        # Durable migration: normalize the EXISTING cache even on the no_change
        # fast path, so a cache written by an older client (native, un-rewritten
        # links) self-heals on its next sync without waiting for a revision bump.
        # Idempotent → a no-op on an already-normalized cache. Best-effort: a
        # normalization hiccup must not fail an otherwise-valid no_change sync.
        normalize_links "$LOCAL_PAGES" || warn "cache link-normalization skipped (non-fatal)"
        log "up to date (sync signature (revision) unchanged: $src_sig)"
        SYNC_OUTCOME="no_change"
        # Recency touch: LRU eviction keys on state-file mtime, and a
        # no_change sync still means this wiki is actively in use.
        touch "$SYNC_STATE_FILE" 2>/dev/null || true
        return 0
    fi
    local page_ids is_multi
    page_ids="$(python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    m = json.load(f)
for p in (m.get("wiki_structure") or {}).get("pages", []):
    print(p["id"])
' "$staging/manifest.json" 2>/dev/null)" || {
        fallback_or_fail "manifest.json is not valid JSON"
        return $?
    }
    is_multi="$(python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    m = json.load(f)
print(1 if m.get("multi_module") else 0)
' "$staging/manifest.json" 2>/dev/null || echo 0)"
    SYNC_PAGES_AVAILABLE="$(printf '%s\n' "$page_ids" | grep -c . || echo 0)"
    SYNC_SIG="$src_sig"
    local fetched=0 failed=0 not_found=0
    while IFS= read -r pid; do
        [ -z "$pid" ] && continue
        local rel_path
        rel_path="$(page_id_to_rel_path "$pid")"
        local dest="$staging/$rel_path"
        mkdir -p "$(dirname "$dest")"
        local url="$base/api/wiki/lookup/page/$key/$pid"
        local code
        # shellcheck disable=SC2086
        code="$(curl -sf --max-time 20 $CORR_ARGS -o "$dest" -w '%{http_code}' "$url" 2>/dev/null || echo 000)"
        case "$code" in
            200) fetched=$((fetched + 1)) ;;
            404) not_found=$((not_found + 1)); rm -f "$dest" ;;
            *)   failed=$((failed + 1)); rm -f "$dest" ;;
        esac
    done <<<"$page_ids"
    if [ $fetched -eq 0 ]; then
        fallback_or_fail "0 pages fetched from $base (404s: $not_found, errors: $failed)"
        return $?
    fi
    [ $failed -gt 0 ] && warn "$failed page(s) failed to download; continuing with the $fetched we got"
    rm -f "$staging/manifest.json"
    # Rewrite intra-wiki links to resolve in the flat layout (origin-aware; see
    # normalize_links). Fail-closed: a normalization error must NOT promote a
    # half-rewritten staging tree over a good cache.
    normalize_links "$staging" || {
        fallback_or_fail "link normalization failed; keeping previous cache"
        return $?
    }
    if [ -d "$LOCAL_PAGES" ]; then
        mv "$LOCAL_PAGES" "$LOCAL_PAGES.old.$$" 2>/dev/null || rm -rf "$LOCAL_PAGES"
    fi
    mv "$staging" "$LOCAL_PAGES" || {
        fallback_or_fail "failed to promote synced pages into $LOCAL_PAGES"
        return $?
    }
    # Same-key race self-heal: if a concurrent sync promoted first, our mv
    # landed the staging dir INSIDE the winner's pages (mv-into-existing-dir
    # semantics). Both racers synced the same wiki, so the winner's content
    # is complete — just drop any nested staging leftovers.
    rm -rf "$LOCAL_PAGES"/.sync-staging.* 2>/dev/null || true
    rm -rf "$LOCAL_PAGES.old.$$" 2>/dev/null || true
    staging=""
    SYNC_PAGES=$fetched
    SYNC_PAGES_FAILED=$failed
    # Partial-download guard (sufficient version): if any page failed with a
    # TRANSIENT error, do NOT record the server signature — leave it empty so the
    # NEXT sync re-downloads instead of taking the no_change fast path and leaving
    # the gap (and every link into it) permanent. A 404 (not_found) is a
    # manifest-vs-served inconsistency retrying cannot fix, so it is only warned.
    local recorded_sig="$src_sig"
    if [ "$failed" -gt 0 ]; then
        recorded_sig=""
        warn "incomplete sync ($failed transient failure(s)); next sync will retry"
    fi
    [ "$not_found" -gt 0 ] && warn "$not_found manifest page(s) not served (404); links into them may be broken"
    write_sync_state "  \"default_key\": \"$key\",
  \"source_sig\": \"$recorded_sig\",
  \"multi_module\": $is_multi,
  \"mode\": \"api\","
    log "synced $fetched page(s) via API from $base (key=$key)"
    # A sync with ANY failed expected page is PARTIAL, not successful — even
    # though the promoted cache is usable (spec amendment, codex round 2).
    if [ $failed -gt 0 ]; then
        SYNC_OUTCOME="partial"
    else
        SYNC_OUTCOME="refreshed"
    fi
    return 0
}

pull_http_source() {
    local base="${PRELUDE_SOURCE%/}"
    case "$base" in
        */"$DEFAULT_KEY") ;;
        *) base="$base/$DEFAULT_KEY" ;;
    esac
    local manifest_url="$base/manifest.json"
    if ! have_curl; then
        fallback_or_fail "curl not found"
        return $?
    fi
    local head
    head="$(curl -sfI --max-time 10 "$manifest_url" 2>/dev/null)" || {
        fallback_or_fail "HEAD $manifest_url failed (server unreachable or 404)"
        return $?
    }
    local src_sig
    src_sig="$(printf '%s' "$head" | awk 'BEGIN{IGNORECASE=1} /^(Last-Modified|ETag):/ {gsub(/\r/,""); print; exit}')"
    src_sig="${src_sig:-no-signature}"
    local last_sig="" last_key=""
    if [ -f "$SYNC_STATE_FILE" ]; then
        last_sig="$(awk -F'"' '/"source_sig"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
        last_key="$(awk -F'"' '/"default_key"/ {print $4; exit}' "$SYNC_STATE_FILE" 2>/dev/null || echo '')"
    fi
    SYNC_SIG="$src_sig"   # visible to telemetry even on the no-change path
    # Same-wiki guard as pull_api_source: rebinding to another wiki must
    # refresh even on a signature collision (e.g. both "no-signature").
    if [ -n "$last_sig" ] && [ "$src_sig" = "$last_sig" ] && [ "$last_key" = "$DEFAULT_KEY" ] && have_usable_cache; then
        log "up to date (server signature unchanged: $src_sig)"
        SYNC_OUTCOME="no_change"
        # Recency touch: LRU eviction keys on state-file mtime, and a
        # no_change sync still means this wiki is actively in use.
        touch "$SYNC_STATE_FILE" 2>/dev/null || true
        return 0
    fi
    staging="$(mktemp -d "${SKILL_DIR}/.sync-staging.XXXXXX")"
    curl -sf --max-time 30 -o "$staging/manifest.json" "$manifest_url" || {
        fallback_or_fail "GET $manifest_url failed"
        return $?
    }
    local page_ids
    page_ids="$(python3 -c '
import json, sys
with open(sys.argv[1]) as f:
    m = json.load(f)
for p in (m.get("wiki_structure") or {}).get("pages", []):
    print(p["id"])
print("index")
' "$staging/manifest.json" 2>/dev/null)" || {
        fallback_or_fail "manifest.json is not valid JSON"
        return $?
    }
    local fetched=0 failed=0 not_found=0
    while IFS= read -r pid; do
        [ -z "$pid" ] && continue
        local url="$base/pages/${pid}.md"
        local dest="$staging/${pid}.md"
        local code
        code="$(curl -sf --max-time 20 -o "$dest" -w '%{http_code}' "$url" 2>/dev/null || echo 000)"
        case "$code" in
            200) fetched=$((fetched + 1)) ;;
            404) not_found=$((not_found + 1)); rm -f "$dest" ;;
            *)   failed=$((failed + 1)); rm -f "$dest" ;;
        esac
    done <<<"$page_ids"
    if [ $fetched -eq 0 ]; then
        fallback_or_fail "0 pages fetched from $base/pages/ (404s: $not_found, errors: $failed)"
        return $?
    fi
    [ $failed -gt 0 ] && warn "$failed page(s) failed; continuing with $fetched"
    rm -f "$staging/manifest.json"
    if [ -d "$LOCAL_PAGES" ]; then
        mv "$LOCAL_PAGES" "$LOCAL_PAGES.old.$$" 2>/dev/null || rm -rf "$LOCAL_PAGES"
    fi
    mv "$staging" "$LOCAL_PAGES" || {
        fallback_or_fail "failed to promote synced pages into $LOCAL_PAGES"
        return $?
    }
    # Same-key race self-heal: if a concurrent sync promoted first, our mv
    # landed the staging dir INSIDE the winner's pages (mv-into-existing-dir
    # semantics). Both racers synced the same wiki, so the winner's content
    # is complete — just drop any nested staging leftovers.
    rm -rf "$LOCAL_PAGES"/.sync-staging.* 2>/dev/null || true
    rm -rf "$LOCAL_PAGES.old.$$" 2>/dev/null || true
    staging=""
    SYNC_PAGES=$fetched
    SYNC_PAGES_FAILED=$failed
    write_sync_state "  \"default_key\": \"$DEFAULT_KEY\",
  \"source_sig\": \"$src_sig\","
    log "synced $fetched page(s) from $base"
    if [ $failed -gt 0 ]; then
        SYNC_OUTCOME="partial"
    else
        SYNC_OUTCOME="refreshed"
    fi
    return 0
}

dispatch_http() {
    local base="${PRELUDE_SOURCE%/}"
    local key="$DEFAULT_KEY"
    local api_probe_url="$base/api/wiki/lookup/list/$key"
    # shellcheck disable=SC2086
    if have_curl \
        && curl -sf --max-time 5 $CORR_ARGS -o /dev/null "$api_probe_url" 2>/dev/null; then
        pull_api_source
    else
        pull_http_source
    fi
}

cmd_sync() {
    local iid=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --interaction-id) iid="${2:-}"; shift 2 || usage ;;
            *) usage ;;
        esac
    done
    set_corr_args "$iid"
    local t0
    t0="$(date +%s)"
    if [ -n "$iid" ] && telemetry_enabled; then
        git_identity
        # Spool only — no network before the real sync work. Both sync events
        # travel in ONE batched flush after the sync finishes.
        spool_event events "$iid" \
            "$(build_envelope sync.started "$iid" '{}' '{}')"
    fi
    DEFAULT_KEY=""
    local rc=0
    if ! resolve_key; then
        # No key resolved -> no cache dir is addressable (LOCAL_PAGES stays
        # empty), so a wrong-wiki lifeline is structurally impossible.
        SYNC_OUTCOME="failed_no_cache"
        rc=1
    elif ! set_layout_for_key "$DEFAULT_KEY"; then
        # Layout refused (symlinked pages root) — nothing may be read or
        # written through it.
        SYNC_OUTCOME="failed_no_cache"
        rc=1
    else
        # Recency touch BEFORE the pull: marks this key in-use so a prune
        # from a CONCURRENT sync of another key can never pick the freshly
        # promoted (state-not-yet-written) dir as the LRU victim (codex r3).
        ensure_state_dir
        touch "$SYNC_STATE_FILE" 2>/dev/null || true
        migrate_legacy_layout
        case "$PRELUDE_SOURCE" in
            file://*)           pull_file_source;   rc=$? ;;
            http://*|https://*) dispatch_http;      rc=$? ;;
            *)
                err "unsupported PRELUDE_SOURCE: $PRELUDE_SOURCE"
                SYNC_OUTCOME="failed_no_cache"
                rc=1
                ;;
        esac
        # Cache cap AFTER a successful pull (never mid-failure: an offline
        # session must not evict wikis it may still need).
        if [ $rc -eq 0 ] && [ "$SYNC_OUTCOME" != "stale_cache" ]; then
            prune_cached_wikis "$DEFAULT_KEY"
        fi
    fi
    # FAQ-first banner (LIFE P3 finding: agents that skip SKILL.md step 3a
    # still read the atlas — put the redirect on their unavoidable path).
    # Injected idempotently into the LOCAL copy only; server files stay pure.
    # Skipped on an identity refusal: pages/ belongs to a different wiki and
    # must not be touched (or legitimized) by this invocation.
    [ "${RESOLVE_REFUSED:-0}" != "1" ] && inject_faq_banner
    if [ -n "$iid" ] && telemetry_enabled; then
        local dur=$(( ($(date +%s) - t0) * 1000 ))
        local detail="{\"sync_outcome\": $(json_str "${SYNC_OUTCOME:-failed_no_cache}"), \"pages_downloaded\": $SYNC_PAGES, \"pages_failed\": $SYNC_PAGES_FAILED, \"pages_available\": $SYNC_PAGES_AVAILABLE, \"source_signature\": $(json_str "$SYNC_SIG")}"
        local extra="{\"outcome\": $(json_str "${SYNC_OUTCOME:-failed_no_cache}"), \"duration_ms\": $dur}"
        queue_event events "$iid" \
            "$(build_envelope sync.finished "$iid" "$detail" "$extra")"
    fi
    return $rc
}

inject_faq_banner() {
    [ -n "$LOCAL_PAGES" ] || return 0   # no wiki bound this call
    local idx="$LOCAL_PAGES/index.md"
    local faq_idx="$LOCAL_PAGES/prelude-faq/index.md"
    [ -f "$idx" ] || return 0
    # Always drop a previously injected banner first (idempotent re-sync).
    if grep -q '<!-- prelude-faq-first -->' "$idx" 2>/dev/null; then
        awk '/<!-- prelude-faq-first -->/{skip=1; next}
             /<!-- \/prelude-faq-first -->/{skip=0; next}
             !skip' "$idx" > "$idx.tmp" && mv "$idx.tmp" "$idx"
    fi
    [ -f "$faq_idx" ] || return 0
    { printf '%s\n' \
        '<!-- prelude-faq-first -->' \
        '> **Read the FAQ AND this atlas together — before any source.** Read' \
        '> [`prelude-faq/index.md`](./prelude-faq/index.md) (previously asked' \
        '> questions with source-verified answers) together with this atlas, then' \
        '> open the relevant module pages it links. Skip the module pages only if a' \
        '> single FAQ page fully answers. Always verify concrete claims against the' \
        '> source files before answering.' \
        '<!-- /prelude-faq-first -->' \
        ''
      cat "$idx"; } > "$idx.tmp" && mv "$idx.tmp" "$idx"
    return 0
}

# ---------------------------------------------------------------------------
# conflict — ported from the legacy report-conflict.sh (best-effort contract:
# NEVER fails the caller; missing args/identity → skip with exit 0, no
# request). Wraps POST /api/wiki/conflicts and additionally queues a
# client-side conflict.reported telemetry event when an interaction id is
# given. The report is a HINT — Prelude re-verifies against source.
# ---------------------------------------------------------------------------

cmd_conflict() {
    local iid="" page="" claim="" source_truth="" source_ref="" note=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --interaction-id) iid="${2:-}"; shift 2 || { warn "conflict: missing option value"; return 0; } ;;
            --page)           page="${2:-}"; shift 2 || { warn "conflict: missing option value"; return 0; } ;;
            --claim)          claim="${2:-}"; shift 2 || { warn "conflict: missing option value"; return 0; } ;;
            --source-truth)   source_truth="${2:-}"; shift 2 || { warn "conflict: missing option value"; return 0; } ;;
            --source-ref)     source_ref="${2:-}"; shift 2 || { warn "conflict: missing option value"; return 0; } ;;
            --note)           note="${2:-}"; shift 2 || { warn "conflict: missing option value"; return 0; } ;;
            *) shift ;;
        esac
    done
    if [ -z "$page" ] || [ -z "$claim" ]; then
        warn "conflict: --page and --claim are required; skipping"
        return 0
    fi
    page="$(normalize_page_id "$page")"
    if ! have_curl || ! have_python; then
        warn "conflict: curl/python3 unavailable; skipping"
        return 0
    fi
    # Identity: configured/bound key → repo+branch (+subfolder — ALWAYS sent
    # in that mode so a whole-repo and a subfolder wiki of the same
    # repo+branch never both match) → cached key from sync state. The cached
    # key comes LAST and never for an unbound generic install: it may belong
    # to the previously bound wiki (codex generic-skill review round 2).
    local key="${PRELUDE_DEFAULT_KEY:-}"
    if [ -z "$key" ] && [ -z "${PRELUDE_REPO:-}${PRELUDE_BRANCH:-}" ]; then
        if [ -z "${PRELUDE_OWNER:-}" ] && [ -z "${PRELUDE_REPO_TYPE:-}" ] \
            && [ -z "${PRELUDE_LANGUAGE:-}" ]; then
            warn "conflict: generic skill with no wiki bound (SKILL.md Step 0); skipping"
            return 0
        fi
        # Bound install without a key: safe only for the install's single
        # cached wiki (per-key + legacy states counted together).
        key="$(single_state_key)"
    fi
    if [ -z "$key" ] && { [ -z "${PRELUDE_REPO:-}" ] || [ -z "${PRELUDE_BRANCH:-}" ]; }; then
        warn "conflict: no wiki key and no PRELUDE_REPO/PRELUDE_BRANCH; skipping"
        return 0
    fi
    local body
    body="$(python3 - "$key" "${PRELUDE_REPO:-}" "${PRELUDE_BRANCH:-}" "${PRELUDE_SUBFOLDER:-}" "$page" "$claim" "$source_truth" "$source_ref" "$note" <<'PY'
import json, sys
key, repo, branch, subfolder, page, claim, truth, ref, note = sys.argv[1:10]
cap = lambda s, n=4000: (s or "")[:n]
body = {"page_id": cap(page, 512), "wiki_claim": cap(claim)}
if key:
    body["key"] = key
elif repo and branch:
    body["repo"], body["branch"] = repo, branch
    body["subfolder"] = subfolder
if truth: body["source_truth"] = cap(truth)
if ref:   body["source_ref"] = cap(ref, 512)
if note:  body["note"] = cap(note)
print(json.dumps(body))
PY
)" || { warn "conflict: failed to build payload; skipping"; return 0; }

    # Optional shared token + interaction correlation. bash 3.2-safe empty-
    # array expansion via the ${arr[@]+...} guard (the regression the old
    # helper's tests exist for).
    HDR=()
    [ -n "${PRELUDE_CONFLICT_TOKEN:-}" ] && \
        HDR=(-H "X-Prelude-Conflict-Token: ${PRELUDE_CONFLICT_TOKEN}")
    [ -n "$iid" ] && HDR=(${HDR[@]+"${HDR[@]}"} -H "X-Prelude-Interaction-ID: $iid")
    local code resp_file
    resp_file="$STATE_DIR/.conflict-resp.$$"
    ensure_state_dir
    # Bounded: connect 2s / total 5s — a dead server must not stall the
    # agent's answer for 10s (codex checkpoint-2 #5).
    code="$(curl -sf --connect-timeout 2 --max-time 5 -o "$resp_file" -w '%{http_code}' \
        -X POST "${PRELUDE_SOURCE%/}/api/wiki/conflicts" \
        -H "Content-Type: application/json" ${HDR[@]+"${HDR[@]}"} \
        --data "$body" 2>/dev/null || echo 000)"
    if [ "$code" = "200" ]; then
        log "reported conflict for page '$page'"
        # Telemetry mirrors REALITY: only emit conflict.reported when the
        # server actually persisted it, carrying its conflict_id/was_new.
        if [ -n "$iid" ] && telemetry_enabled; then
            git_identity
            local detail
            detail="$(python3 - "$resp_file" "$page" <<'PYD' 2>/dev/null || printf '{"page_id": %s}' "$(json_str "$page")"
import json, sys
d = {}
try:
    with open(sys.argv[1]) as f:
        r = json.load(f)
    if r.get("id") is not None: d["conflict_id"] = r["id"]
    if r.get("was_new") is not None: d["was_new"] = bool(r["was_new"])
except Exception:
    pass
d["page_id"] = sys.argv[2]
print(json.dumps(d))
PYD
)"
            queue_event events "$iid" \
                "$(build_envelope conflict.reported "$iid" "$detail" '{}')"
        fi
    else
        warn "conflict: server returned $code (non-blocking, ignored)"
    fi
    rm -f "$resp_file"
    return 0
}

# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

[ $# -ge 1 ] || usage
# Global binding flags BEFORE the subcommand — the flag form keeps every
# invocation starting with `bash .../prelude.sh`, so ONE narrow permission
# rule (and the SKILL.md allowed-tools pre-approval) covers all calls.
# Env-var-prefix invocation still works, but permission patterns match on
# the command's first word, so flags are the taught form.
while [ $# -gt 1 ]; do
    case "$1" in
        --key)       PRELUDE_DEFAULT_KEY="${2:?}"; shift 2 ;;
        --repo)      PRELUDE_REPO="${2:?}"; shift 2 ;;
        --branch)    PRELUDE_BRANCH="${2:?}"; shift 2 ;;
        --subfolder) PRELUDE_SUBFOLDER="${2:-}"; shift 2 ;;
        --owner)     PRELUDE_OWNER="${2:?}"; shift 2 ;;
        --repo-type) PRELUDE_REPO_TYPE="${2:?}"; shift 2 ;;
        --language)  PRELUDE_LANGUAGE="${2:?}"; shift 2 ;;
        *) break ;;
    esac
done
export PRELUDE_DEFAULT_KEY PRELUDE_REPO PRELUDE_BRANCH PRELUDE_SUBFOLDER \
    PRELUDE_OWNER PRELUDE_REPO_TYPE PRELUDE_LANGUAGE 2>/dev/null || true
subcmd="$1"; shift
case "$subcmd" in
    start)   cmd_start "$@" ;;
    sync)    cmd_sync "$@" ;;
    list)    cmd_list "$@" ;;
    clean)   cmd_clean "$@" ;;
    use)     cmd_use "$@" ;;
    conflict) cmd_conflict "$@" ;;
    search) cmd_search "$@" ;;
    finish) cmd_finish "$@" ;;
    flush)  cmd_flush "$@" ;;
    *) usage ;;
esac

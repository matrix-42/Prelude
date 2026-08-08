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
PRELUDE_SKILL_VERSION="${PRELUDE_SKILL_VERSION:-2.4.0}"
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
    err "usage: prelude.sh [--key K | --repo R --branch B [--subfolder S]] [--target-path DIR] [--federated] resolve|start|sync|list|use|search|conflict|finish|flush|clean [options]  (see SKILL.md)"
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
    # Freeze the interaction's identity (or its federated marker) so every
    # later command in this interaction resolves to the same wiki.
    snapshot_save "$iid"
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
# every successful online resolve records the FULL identity -> key; the
# offline path answers ONLY exact identity hits. The cache key includes
# owner and repo type: two owners (or two forges) can host same-named
# repos on the same branch, and a 3-part key would let one overwrite the
# other and hand back the wrong wiki offline. Entries written by older
# versions (3-part join) never match a 5-part lookup — they are dead
# weight, re-resolved online, never a wrong answer.
#
# Writers SERIALIZE on a mkdir lock (mkdir is atomic on every POSIX fs;
# flock(1) does not exist on stock macOS). This is required for
# correctness, not politeness: the offline lookup walks the working path
# UP to the repo root, so losing a concurrently-written SCOPED entry while
# a whole-repo entry survives would make a later offline resolve land on
# the broader (wrong) wiki instead of re-resolving. Stale locks (a killed
# writer) are broken after ~2s; lock failure falls back to writing
# unlocked — availability over strictness, and the window is then no worse
# than the pre-lock behavior.
_bindings_lock_acquire() {
    local lock="$BINDINGS_FILE.lock" i=0
    while ! mkdir "$lock" 2>/dev/null; do
        i=$((i + 1))
        if [ $i -gt 40 ]; then
            # ~2s of contention: assume a dead holder, break the lock.
            rm -rf "$lock" 2>/dev/null || true
            mkdir "$lock" 2>/dev/null && return 0
            return 1
        fi
        sleep 0.05 2>/dev/null || sleep 1
    done
    return 0
}
_bindings_lock_release() { rm -rf "$BINDINGS_FILE.lock" 2>/dev/null || true; }

bindings_record() { # $1=repo $2=branch $3=subfolder $4=key $5=owner $6=repo_type
    ensure_state_dir
    local locked=0
    _bindings_lock_acquire && locked=1
    python3 - "$BINDINGS_FILE" "$1" "$2" "$3" "$4" "${5:-}" "${6:-}" <<'PY' 2>/dev/null || true
import json, os, sys
path, repo, branch, sub, key, owner, rtype = sys.argv[1:8]
# repo/owner/type lowercased: catalog casing and remote-URL casing differ
# routinely (MonoRepo vs monorepo.git); branch stays exact.
k = "\x00".join((rtype.lower(), owner.lower(), repo.lower(), branch, sub))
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
    d.pop(k, None)          # re-insert at the end = most recently written
    d[k] = key
    # Bounded growth: one branch-map entry accumulates per branch ever
    # seen (a pipeline that opens a worktree per ticket adds one forever),
    # and the whole file is parsed on EVERY resolve. Keep the most recently
    # written entries of each class; dicts preserve insertion order, so
    # re-inserting a key moves it to the end = least-recently-written falls
    # off the front. Identity->key and branch-map are capped separately so
    # a flood of branches can never evict the offline identity records.
    for pref, cap in ((True, 200), (False, 200)):
        ks = [x for x in d if x.startswith("branch-map\x00") is pref]
        for old in ks[:-cap]:
            del d[old]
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
    [ "$locked" = "1" ] && _bindings_lock_release
    return 0
}

bindings_lookup() { # $1=repo $2=branch $3=subfolder $4=owner $5=repo_type -> key on stdout ('' miss)
    [ -f "$BINDINGS_FILE" ] || return 0
    python3 - "$BINDINGS_FILE" "$1" "$2" "$3" "${4:-}" "${5:-}" <<'PY' 2>/dev/null || true
import json, sys
path, repo, branch, sub, owner, rtype = sys.argv[1:7]
try:
    with open(path) as f:
        d = json.load(f)
    print(d.get("\x00".join((rtype.lower(), owner.lower(), repo.lower(),
                             branch, sub)), ""))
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

# Interaction snapshots — one JSON per interaction id, written by `start`,
# loaded by every later command that names the same interaction. Purpose:
# the identity chosen when the interaction began is IMMUTABLE for its whole
# life. Four separate processes (start/sync/use/finish) otherwise each trust
# whatever flags the agent happens to pass, and a mid-interaction cwd or
# flag drift would silently re-home the question to another wiki. A corrupt
# snapshot fails CLOSED (identity must never be guessed); a missing one is
# normal (pre-snapshot agents, bare invocations) and falls through to flags.
# Federated snapshots mark the interaction federated but carry no single
# identity — each candidate is addressed per-command via --federated --key.
snapshot_save() { # $1=interaction_id
    ensure_state_dir
    mkdir -p "$STATE_DIR/interactions" 2>/dev/null || true
    # Best-effort, but never SILENT: without a snapshot the interaction
    # falls back to trusting per-command flags (pre-2.4 behavior), and the
    # operator should know the freeze is off.
    python3 - "$STATE_DIR/interactions/$1.json" <<'PY' 2>/dev/null || \
        warn "interaction snapshot could not be written — identity freeze disabled for $1"
import json, os, sys
path = sys.argv[1]
e = os.environ
d = {
    "key": e.get("PRELUDE_DEFAULT_KEY") or "",
    "repo": e.get("PRELUDE_REPO") or "",
    "branch": e.get("PRELUDE_BRANCH") or "",
    "subfolder": e.get("PRELUDE_SUBFOLDER") or "",
    "owner": e.get("PRELUDE_OWNER") or "",
    "repo_type": e.get("PRELUDE_REPO_TYPE") or "",
    "language": e.get("PRELUDE_LANGUAGE") or "",
    "federated": e.get("PRELUDE_FEDERATED") == "1",
}
# Newlines in identity fields would break the fixed-order load protocol —
# such an identity is invalid anyway; refuse to persist it.
if any("\n" in v for v in d.values() if isinstance(v, str)):
    raise SystemExit(1)
tmp = path + ".tmp.%d" % os.getpid()
with open(tmp, "w") as f:
    json.dump(d, f)
os.replace(tmp, path)
# Bounded growth: keep the newest 500 snapshots.
snap_dir = os.path.dirname(path)
names = sorted(os.listdir(snap_dir),
               key=lambda n: os.path.getmtime(os.path.join(snap_dir, n)))
for n in names[:-500]:
    try:
        os.unlink(os.path.join(snap_dir, n))
    except OSError:
        pass
PY
}

snapshot_load() { # $1=interaction_id ; 0 = loaded/na, exits 2 on corrupt
    local f="$STATE_DIR/interactions/$1.json"
    [ -f "$f" ] || return 0
    local out
    out="$(python3 - "$f" <<'PY' 2>/dev/null
import json, sys
d = json.load(open(sys.argv[1]))
if d.get("federated"):
    print("FEDERATED")
    raise SystemExit
for k in ("key", "repo", "branch", "subfolder", "owner",
          "repo_type", "language"):
    print(d.get(k) or "")
PY
)" || out=""
    if [ -z "$out" ]; then
        err "interaction snapshot unreadable: $f"
        err "refusing to continue with guessed identity (fail closed) — start a new interaction"
        exit 2
    fi
    if [ "$out" = "FEDERATED" ]; then
        # Identity is per-candidate; the agent addresses each via
        # --federated --key (sync) or --key (use/finish attribution).
        # ENFORCED for sync: a keyed sync that forgot --federated would
        # emit a keyed sync event and let one wiki claim the interaction
        # before any page is read — exactly what federation exists to
        # prevent. use/finish/search keep their keys: those are the
        # attribution channel, emitted after pages were actually read.
        if [ "${_SNAP_SUBCMD:-}" = "sync" ] && \
           [ "${PRELUDE_FEDERATED:-0}" != "1" ] && \
           [ -n "${PRELUDE_DEFAULT_KEY:-}" ]; then
            warn "interaction $1 is federated — forcing --federated semantics on this sync"
            _FED_LAYOUT_KEY="$PRELUDE_DEFAULT_KEY"
            PRELUDE_DEFAULT_KEY=""
            PRELUDE_FEDERATED=1
            export PRELUDE_DEFAULT_KEY PRELUDE_FEDERATED 2>/dev/null || true
        fi
        return 0
    fi
    local s_key s_repo s_branch s_sub s_owner s_type s_lang
    {
        IFS= read -r s_key; IFS= read -r s_repo; IFS= read -r s_branch
        IFS= read -r s_sub; IFS= read -r s_owner; IFS= read -r s_type
        IFS= read -r s_lang
    } <<EOF
$out
EOF
    # A snapshot with no identity at all records "started unbound". Later
    # commands may legitimately carry the freshly-resolved identity (the
    # projection backfill path) — never wipe their flags with emptiness.
    if [ -z "$s_key$s_repo$s_branch" ]; then
        return 0
    fi
    PRELUDE_DEFAULT_KEY="$s_key"; PRELUDE_REPO="$s_repo"
    PRELUDE_BRANCH="$s_branch"; PRELUDE_SUBFOLDER="$s_sub"
    PRELUDE_OWNER="$s_owner"; PRELUDE_REPO_TYPE="$s_type"
    PRELUDE_LANGUAGE="$s_lang"
    export PRELUDE_DEFAULT_KEY PRELUDE_REPO PRELUDE_BRANCH \
        PRELUDE_SUBFOLDER PRELUDE_OWNER PRELUDE_REPO_TYPE \
        PRELUDE_LANGUAGE 2>/dev/null || true
    return 0
}

# Publish a runtime-resolved key to the telemetry environment. build_envelope
# runs in a python SUBPROCESS and sees only EXPORTED variables; both blanket
# export statements execute before subcommand dispatch, so a key resolved
# inside a subcommand never reaches any envelope unless exported here — the
# events of a correctly-resolved generic install would all carry a null
# repo_key, making its usage unattributable and keeping its questions out of
# every FAQ. Federated mode deliberately stays keyless: when several wikis
# are synced for one interaction, no single one may claim the interaction
# before its pages are actually used (`use --key ...` carries attribution).
adopt_resolved_key() {
    DEFAULT_KEY="$1"
    if [ "${PRELUDE_FEDERATED:-0}" != "1" ]; then
        PRELUDE_DEFAULT_KEY="$1"
        export PRELUDE_DEFAULT_KEY 2>/dev/null || true
    fi
}

resolve_key() {
    # RESOLVE_REFUSED=1 marks identity-level refusals (unbound generic
    # install) — callers must not touch any cache dir on that path.
    RESOLVE_REFUSED=0
    # Federated invocation: the key on the command line addresses cache
    # layout ONLY (which pages/<key>/ dir to sync); it is stashed out of
    # PRELUDE_DEFAULT_KEY at dispatch so envelopes stay keyless.
    if [ -n "${_FED_LAYOUT_KEY:-}" ]; then
        DEFAULT_KEY="$_FED_LAYOUT_KEY"
        return 0
    fi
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
            adopt_resolved_key "$only_key"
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
        # The resolve endpoint matches on repo+branch alone (owner-blind).
        # When the caller supplied an owner, verify it against the key's
        # owner segment — two owners can host same-named repos, and
        # answering from the other owner's wiki is silently wrong.
        if [ -n "${PRELUDE_OWNER:-}" ]; then
            local key_owner
            key_owner="$(printf '%s' "$resolved" | awk -F'__' '{print $2}')"
            if [ -n "$key_owner" ] && \
               [ "$(printf '%s' "$key_owner" | tr '[:upper:]' '[:lower:]')" != \
                 "$(printf '%s' "$PRELUDE_OWNER" | tr '[:upper:]' '[:lower:]')" ]; then
                err "resolved key belongs to owner '$key_owner', not '$PRELUDE_OWNER' — refusing (same-named repo under a different owner)."
                return 1
            fi
        fi
        adopt_resolved_key "$resolved"
        bindings_record "$PRELUDE_REPO" "$PRELUDE_BRANCH" "${PRELUDE_SUBFOLDER:-}" "$resolved" \
            "${PRELUDE_OWNER:-}" "${PRELUDE_REPO_TYPE:-}"
        return 0
    fi
    # Offline: exact identity hit in bindings.json only — never a foreign key.
    local cached_key
    cached_key="$(bindings_lookup "$PRELUDE_REPO" "$PRELUDE_BRANCH" "${PRELUDE_SUBFOLDER:-}" \
        "${PRELUDE_OWNER:-}" "${PRELUDE_REPO_TYPE:-}")"
    if [ -n "$cached_key" ]; then
        warn "resolve endpoint unreachable — using previously bound key: $cached_key"
        adopt_resolved_key "$cached_key"
        return 0
    fi
    # Legacy allowance: a pre-2.3 bound install (identity from config.env,
    # not a runtime export) may still carry its key in the old single-slot
    # state file — its identity never changes, so this cannot cross wikis.
    if [ -z "${_ENV_REPO:-}${_ENV_BRANCH:-}" ] && [ -f "$LEGACY_SYNC_STATE_FILE" ]; then
        cached_key="$(awk -F'"' '/"default_key"/ {print $4; exit}' "$LEGACY_SYNC_STATE_FILE" 2>/dev/null || echo '')"
        if [ -n "$cached_key" ]; then
            warn "resolve endpoint unreachable — using cached key (legacy state): $cached_key"
            adopt_resolved_key "$cached_key"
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
        # session must not evict wikis it may still need). A FEDERATED sync
        # never prunes: it protects only its own key, and the interaction's
        # sibling wiki — synced moments ago — must survive until the union
        # is read; the next ordinary sync applies the cap.
        if [ $rc -eq 0 ] && [ "$SYNC_OUTCOME" != "stale_cache" ] \
            && [ "${PRELUDE_FEDERATED:-0}" != "1" ]; then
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
# resolve — mechanized wiki resolution (SKILL.md Step 0, both install kinds).
#
# Derives the checkout's identity from the CALLER's working directory (or
# --target-path), matches it client-side against the server catalog, and
# prints a machine-readable verdict the agent copies into flags. The rules
# live here, in code with tests, because the prose version of this step is
# skippable and was skipped in the field; and because the resolve endpoint
# is owner-blind while the catalog carries full identity.
#
# Matching deliberately ignores repo_type/forge and compares owner+repo
# case-insensitively: a wiki onboarded from one forge is routinely consumed
# from a mirror of the same repository on another forge (observed in
# production deployments).
#
# Verdicts (first line is always `PRELUDE_RESOLVE verdict=<v>`):
#   resolved      — exactly one wiki fits; FLAGS line is ready to paste.
#   federated     — position gives nothing (implicit repo root) and 2 wikis
#                   fit: sync BOTH (each `sync --federated --key <k>`), read
#                   both indexes, attribute `use` per page's own wiki.
#   ask           — ambiguous or underivable in a way only the user can
#                   settle; REASON + CANDIDATE lines carry what to show.
#   no_wiki       — checkout derived fine but this repo has no wiki at all.
#   resolved_pin  — nothing derivable (not a checkout / catalog offline)
#                   and the install carries a pinned key: use the pin.
# The pin NEVER overrides position evidence: it only answers when there is
# no checkout to derive from, or breaks a branch-level dead end explicitly
# surfaced as PIN for the agent to validate against the candidates.
# ---------------------------------------------------------------------------
cmd_resolve() {
    # Accept --target-path AFTER the subcommand too: agents naturally write
    # `resolve --target-path X`, and silently ignoring a misplaced flag
    # would resolve against the wrong directory.
    # --assume-branch <B>: mechanizes the SECOND half of the ancestor rule.
    # When the checkout's own branch has no wiki and the agent has proven B
    # a unique true ancestor (merge-base), rerunning with --assume-branch B
    # lets the SCRIPT redo the whole positional/federation decision on B's
    # wikis — the agent never hand-picks among B's whole-repo/scoped
    # entries. The pin is ignored in this mode: the agent already holds
    # stronger, checkout-specific evidence.
    local assume_branch=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --target-path)   PRELUDE_TARGET_PATH="${2:?}"; shift 2 ;;
            --assume-branch) assume_branch="${2:?}"; shift 2 ;;
            *) shift ;;
        esac
    done
    local tgt="${PRELUDE_TARGET_PATH:-$PWD}" explicit=0
    [ -n "${PRELUDE_TARGET_PATH:-}" ] && explicit=1
    if [ ! -d "$tgt" ]; then
        echo "PRELUDE_RESOLVE verdict=ask"
        echo "REASON target path does not exist: $tgt"
        return 0
    fi
    local remote="" branch="" prefix="" in_git=1
    git -C "$tgt" rev-parse --git-dir >/dev/null 2>&1 || in_git=0
    if [ "$in_git" = "1" ]; then
        remote="$(git -C "$tgt" remote get-url origin 2>/dev/null || printf '')"
        branch="$(git -C "$tgt" rev-parse --abbrev-ref HEAD 2>/dev/null || printf '')"
        prefix="$(git -C "$tgt" rev-parse --show-prefix 2>/dev/null || printf '')"
    fi
    local orig_branch=""
    if [ -n "$assume_branch" ]; then
        orig_branch="$branch"
        branch="$assume_branch"
        PRELUDE_DEFAULT_KEY=""   # evidence mode: no pin may tiebreak here
    fi
    # No checkout evidence at all -> the pin is the only defined answer.
    if [ "$in_git" = "0" ] || [ -z "$remote" ]; then
        if [ -n "${PRELUDE_DEFAULT_KEY:-}" ]; then
            echo "PRELUDE_RESOLVE verdict=resolved_pin"
            echo "KEY ${PRELUDE_DEFAULT_KEY}"
            [ "$in_git" = "0" ] \
                && echo "REASON not a git checkout — using the install's pinned wiki" \
                || echo "REASON checkout has no 'origin' remote — using the install's pinned wiki"
            return 0
        fi
        echo "PRELUDE_RESOLVE verdict=ask"
        [ "$in_git" = "0" ] \
            && echo "REASON not a git checkout and no pinned wiki — ask the user which repository/branch (then rerun with --target-path or pass identity flags from \`list\`)" \
            || echo "REASON checkout has no 'origin' remote and no pinned wiki — ask the user"
        return 0
    fi
    if ! have_curl || ! have_python; then
        err "resolve: curl + python3 required"
        return 1
    fi
    local catalog
    catalog="$(curl -sf --max-time 10 "${PRELUDE_SOURCE%/}/api/wiki/lookup/list" 2>/dev/null || printf '')"
    if [ -z "$catalog" ]; then
        # Catalog unreachable: previously-recorded binding for this exact
        # derived identity, walking the working path from its own scope up
        # to the repo root (a binding recorded for `svc_repo` answers
        # `svc_repo/api/src` too); else pin, else ask.
        local d_owner d_repo walk off_key=""
        d_owner="$(python3 -c "
import re, sys
u = sys.argv[1].strip()
u = re.sub(r'^ssh://', '', u)
u = re.sub(r'^[A-Za-z0-9_.-]+@([^:/]+)[:/]', r'\1/', u)
u = re.sub(r'^https?://', '', u)
u = re.sub(r'^[^/]+/', '', u, count=1)
u = u[:-4] if u.endswith('.git') else u
p = [x for x in u.split('/') if x]
print(p[-2] if len(p) >= 2 else '')" "$remote" 2>/dev/null || printf '')"
        d_repo="$(basename "${remote%.git}")"
        walk="${prefix%/}"
        while :; do
            off_key="$(bindings_lookup "$d_repo" "$branch" "$walk" "$d_owner" "")"
            [ -n "$off_key" ] && break
            [ -z "$walk" ] && break
            case "$walk" in
                */*) walk="${walk%/*}" ;;
                *)   walk="" ;;
            esac
        done
        if [ -n "$off_key" ]; then
            # Reconstruct the FLAGS identity from the key's own segments
            # (type__owner__repo__b-hash__lang) plus the derived branch and
            # the binding's scope — offline commands then carry the same
            # telemetry dimensions as online ones.
            echo "PRELUDE_RESOLVE verdict=resolved"
            echo "KEY $off_key"
            python3 -c '
import shlex, sys
key, branch, sub = sys.argv[1:4]
p = key.split("__")
q = shlex.quote
print("FLAGS --key %s --repo %s --branch %s --subfolder %s --owner %s"
      " --repo-type %s --language %s"
      % (q(key), q(p[2] if len(p) > 2 else ""), q(branch), q(sub),
         q(p[1] if len(p) > 1 else ""), q(p[0] if p else ""),
         q(p[4] if len(p) > 4 else "en")))' \
                "$off_key" "$branch" "$walk" 2>/dev/null \
                || echo "FLAGS --key $off_key"
            echo "REASON catalog unreachable — previously-bound identity hit"
            return 0
        fi
        if [ -n "${PRELUDE_DEFAULT_KEY:-}" ]; then
            # The pin ships with its own identity (config.env). A checkout
            # that CONTRADICTS it must not be silently answered from the
            # pin — a bound install invoked from another repository would
            # otherwise resolve to the wrong wiki whenever the catalog is
            # down. Same-identity or unknown-identity pins pass through.
            local drepo dlow plow downer polow
            drepo="$(basename "${remote%.git}")"
            dlow="$(printf '%s' "$drepo" | tr '[:upper:]' '[:lower:]')"
            plow="$(printf '%s' "${PRELUDE_REPO:-}" | tr '[:upper:]' '[:lower:]')"
            downer="$(basename "$(dirname "${remote%.git}")" | tr '[:upper:]' '[:lower:]')"
            polow="$(printf '%s' "${PRELUDE_OWNER:-}" | tr '[:upper:]' '[:lower:]')"
            # A key-only pin (config identity stripped) must not fail open:
            # the key itself carries owner and repo (type__owner__repo__
            # b-hash__lang) — recover them for the comparison. The branch
            # is hashed into the key and stays unverifiable.
            if [ -z "$plow" ]; then
                plow="$(printf '%s' "$PRELUDE_DEFAULT_KEY" | awk -F'__' '{print $3}' | tr '[:upper:]' '[:lower:]')"
            fi
            if [ -z "$polow" ]; then
                polow="$(printf '%s' "$PRELUDE_DEFAULT_KEY" | awk -F'__' '{print $2}' | tr '[:upper:]' '[:lower:]')"
            fi
            if { [ -n "$plow" ] && [ "$plow" != "$dlow" ]; } || \
               { [ -n "$polow" ] && [ -n "$downer" ] && [ "$polow" != "$downer" ]; } || \
               { [ -n "${PRELUDE_BRANCH:-}" ] && [ -n "$branch" ] && \
                 [ "$branch" != "HEAD" ] && [ "${PRELUDE_BRANCH}" != "$branch" ]; }; then
                echo "PRELUDE_RESOLVE verdict=ask"
                echo "REASON catalog unreachable and the checkout ($drepo@$branch) contradicts the pinned wiki (${PRELUDE_REPO:-?}@${PRELUDE_BRANCH:-?}) — ask the user"
                return 0
            fi
            echo "PRELUDE_RESOLVE verdict=resolved_pin"
            echo "KEY ${PRELUDE_DEFAULT_KEY}"
            echo "REASON catalog unreachable — falling back to the pinned wiki"
            return 0
        fi
        echo "PRELUDE_RESOLVE verdict=ask"
        echo "REASON catalog unreachable and this identity was never bound — tell the user the server is unreachable"
        return 0
    fi
    # The heredoc IS python's stdin (the program text), so the catalog must
    # travel by file, not pipe — piping would race the program for stdin.
    local cat_file
    cat_file="$(mktemp "${TMPDIR:-/tmp}/prelude-catalog.XXXXXX" 2>/dev/null)" || {
        err "resolve: mktemp failed"; return 1; }
    printf '%s' "$catalog" > "$cat_file"
    ensure_state_dir
    python3 - "$remote" "$branch" "$prefix" \
        "$explicit" "${PRELUDE_DEFAULT_KEY:-}" "$cat_file" \
        "$PRELUDE_MAX_CACHED_WIKIS" "$BINDINGS_FILE" "$tgt" "$orig_branch" <<'PY'
import json, os, re, subprocess, sys

(remote, branch, prefix, explicit, pin, cat_file, cache_cap,
 bindings_file, checkout, orig_branch) = sys.argv[1:11]
try:
    cache_cap = int(cache_cap)
except ValueError:
    cache_cap = 5


def _cap_entries(d):
    """Bounded growth: a branch-map entry accumulates per branch ever seen
    (a pipeline opening a worktree per ticket adds one forever), and the
    whole file is parsed on EVERY resolve. Keep the most recently written
    entries; dicts preserve insertion order, so a re-inserted key moves to
    the end and the least-recently-written falls off the front.
    Identity->key and branch-map are capped SEPARATELY so a flood of
    branches can never evict the offline identity records."""
    for is_map, cap in ((True, 200), (False, 200)):
        ks = [x for x in d if x.startswith("branch-map\x00") is is_map]
        for old in ks[:-cap]:
            del d[old]


def record_binding(owner, repo, entry):
    """Persist derived-identity -> key so the OFFLINE path can answer the
    same checkout later. Keyed WITHOUT repo_type: the client cannot derive
    its forge from a remote URL, so a type-qualified key would never hit;
    owner (derived, lowercased) already prevents same-named-repo
    collisions. Repo/owner lowercased — the catalog's casing and the remote
    URL's casing routinely differ.

    Serialized on the same mkdir lock as bindings_record: the offline
    lookup walks the working path upward, so a LOST scoped entry while a
    whole-repo entry survives would resolve a deeper path to the broader
    (wrong) wiki. Lock failure degrades to an unlocked write."""
    import time
    k = "\x00".join(("", owner.lower(), repo.lower(),
                     entry.get("branch") or "",
                     entry.get("subfolder") or ""))
    lock = bindings_file + ".lock"
    locked = False
    for _ in range(40):
        try:
            os.mkdir(lock)
            locked = True
            break
        except OSError:
            time.sleep(0.05)
    if not locked:
        try:
            import shutil
            shutil.rmtree(lock, ignore_errors=True)
            os.mkdir(lock)
            locked = True
        except OSError:
            pass
    try:
        for _ in range(2):
            try:
                with open(bindings_file) as f:
                    d = json.load(f)
                if not isinstance(d, dict):
                    d = {}
            except Exception:
                d = {}
            d.pop(k, None)      # re-insert at the end (see _cap below)
            d[k] = entry["key"]
            _cap_entries(d)
            tmp = bindings_file + ".tmp.%d" % os.getpid()
            with open(tmp, "w") as f:
                json.dump(d, f, indent=2)
            os.replace(tmp, bindings_file)
            try:
                with open(bindings_file) as f:
                    if json.load(f).get(k) == entry["key"]:
                        break
            except Exception:
                pass
    except Exception:
        pass  # binding memory is an optimization, never a blocker
    finally:
        if locked:
            try:
                import shutil
                shutil.rmtree(lock, ignore_errors=True)
            except Exception:
                pass
explicit = explicit == "1"
prefix = prefix.strip("/")

def norm_remote(url):
    """owner/repo from ssh or https git URL, lowercased; '' on failure."""
    u = url.strip()
    u = re.sub(r"^ssh://", "", u)
    u = re.sub(r"^[A-Za-z0-9_.-]+@([^:/]+)[:/]", r"\1/", u)   # git@host:o/r
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^[^/]+/", "", u, count=1)                    # drop host
    u = u[:-4] if u.endswith(".git") else u
    parts = [p for p in u.split("/") if p]
    if len(parts) < 2:
        return "", ""
    return parts[-2].lower(), parts[-1].lower()

owner, repo = norm_remote(remote)
if not repo:
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON could not parse owner/repo from remote: %s" % remote)
    raise SystemExit

try:
    with open(cat_file) as _f:
        wikis = json.load(_f).get("wikis") or []
except Exception:
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON catalog response unparsable — tell the user")
    raise SystemExit

def flags(e):
    # The agent pastes this line verbatim into a Bash command — every value
    # must be shell-quoted (branch names may carry ;, $(), &, spaces...).
    import shlex
    q = shlex.quote
    return ("--key %s --repo %s --branch %s --subfolder %s --owner %s "
            "--repo-type %s --language %s") % (
        q(e["key"]), q(e.get("repo") or ""), q(e.get("branch") or ""),
        q(e.get("subfolder") or ""),
        q(e.get("owner") or ""), q(e.get("repo_type") or ""),
        q(e.get("language") or "en"))

def cand_line(e):
    return "CANDIDATE %s %s/%s branch=%s subfolder=%s" % (
        e["key"], e.get("owner"), e.get("repo"),
        e.get("branch"), e.get("subfolder") or "(whole repo)")

# owner+repo, case-insensitive; forge/repo_type deliberately not compared.
mine = [e for e in wikis
        if (e.get("repo") or "").lower() == repo
        and (e.get("owner") or "").lower() == owner]
if not mine:
    # Same repo name under a DIFFERENT owner is a trap, not a match.
    name_only = [e for e in wikis if (e.get("repo") or "").lower() == repo]
    print("PRELUDE_RESOLVE verdict=no_wiki")
    print("REASON repository %s/%s has no wiki on this Prelude server%s"
          % (owner, repo,
             " (a same-named repo exists under owner '%s' — NOT usable)"
             % name_only[0].get("owner") if name_only else ""))
    if pin:
        print("PIN %s" % pin)
        print("NOTE the install pins a wiki for a different repository —"
              " ask the user before answering from it")
    raise SystemExit

# Entries whose branch/subfolder the server could not read are never
# auto-picked. When such an entry could PLAUSIBLY be the right answer for
# this checkout (its branch is unreadable, or it sits on the current
# branch with an unreadable scope), an auto-pick that ignores it would be
# a guess — ask instead. Otherwise it is surfaced as a NOTE only.
null_meta = [e for e in mine if e.get("branch") is None
             or e.get("subfolder") is None]
mine = [e for e in mine if e not in null_meta]
null_blocking = [e for e in null_meta
                 if e.get("branch") is None or e.get("branch") == branch]


def null_gate():
    """Call before any resolved/federated verdict; asks when a
    metadata-unreadable entry could alter the decision."""
    if not null_blocking:
        return
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON %d catalog entr%s for this repository ha%s unreadable"
          " metadata and could match this checkout — never auto-pick over"
          " them; ask the user"
          % (len(null_blocking),
             "y" if len(null_blocking) == 1 else "ies",
             "s" if len(null_blocking) == 1 else "ve"))
    for e in null_blocking[:4]:
        print(cand_line(e) + "  (metadata unreadable)")
    for e in mine[:6]:
        print(cand_line(e))
    raise SystemExit


def unique_or_none(entries):
    """Exactly-one wins; a tie broken by the pin ONLY when the pin is one
    of the tied entries (a tie among equals does not contradict location
    evidence); otherwise None → the caller must ask."""
    if len(entries) == 1:
        return entries[0]
    if pin:
        pinned = [e for e in entries if e["key"] == pin]
        if len(pinned) == 1:
            return pinned[0]
    return None


def ask_tie(entries, what):
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON %d equally-matching %s entries — catalog order must not"
          " decide; ask the user" % (len(entries), what))
    for e in entries[:8]:
        print(cand_line(e))
    raise SystemExit

if branch == "HEAD":
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON detached HEAD — no branch to match; ask or use --target-path")
    for e in mine[:8]:
        print(cand_line(e))
    raise SystemExit

same_branch = [e for e in mine if e.get("branch") == branch]


def _map_key(b):
    return "\x00".join(("branch-map", owner, repo.lower(), b))


def _map_load(b):
    try:
        with open(bindings_file) as f:
            return json.load(f).get(_map_key(b), "")
    except Exception:
        return ""


def _map_save(b, eff):
    """Remember 'personal branch b resolves via catalog branch eff' —
    a CONFIRMED decision (proven ancestry or an explicit --assume-branch),
    never a guess. Reused on every later question on the same branch."""
    try:
        try:
            with open(bindings_file) as f:
                d = json.load(f)
            if not isinstance(d, dict):
                d = {}
        except Exception:
            d = {}
        d.pop(_map_key(b), None)
        d[_map_key(b)] = eff
        _cap_entries(d)
        tmp = bindings_file + ".map.%d" % os.getpid()
        with open(tmp, "w") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, bindings_file)
    except Exception:
        pass


# An explicit --assume-branch IS the confirmation — record the mapping.
if orig_branch and branch != orig_branch:
    _map_save(orig_branch, branch)


def _is_ancestor(b_ref, of="HEAD"):
    """True iff b_ref's tip is literally in of's history."""
    try:
        return subprocess.run(
            ["git", "-C", checkout, "merge-base", "--is-ancestor",
             b_ref, of], capture_output=True, timeout=10).returncode == 0
    except Exception:
        return False


def _qualifying_ref(name):
    """First ref form of `name` (origin/name, then local name) that BOTH
    exists and is an ancestor of HEAD. origin/B routinely advances past a
    fork point — its tip then no longer sits in HEAD's history — while the
    LOCAL B still marks where the fork happened; either form qualifies."""
    for ref in ("origin/" + name, name):
        try:
            r = subprocess.run(["git", "-C", checkout, "rev-parse",
                                "--verify", "--quiet", ref + "^{commit}"],
                               capture_output=True, timeout=10)
            if r.returncode == 0 and _is_ancestor(ref):
                return ref
        except Exception:
            pass
    return None


if not same_branch and branch and branch != "HEAD":
    # The checkout's branch has no wiki — the common case on personal /
    # fix branches. The ancestor rule is pure git mechanics, so the
    # script runs it instead of prescribing it to the agent: a candidate
    # branch qualifies ONLY if its tip is in HEAD's history (merge-base
    # ranking alone can crown a sibling — never used); among qualifiers
    # the unique NEAREST one (its tip descends from every other
    # qualifier's tip) is adopted as the effective branch. Ties, zero
    # qualifiers, or unresolvable refs fall through to ask.
    cand_branches = sorted({e.get("branch") for e in mine if e.get("branch")})
    quals = []
    for b in cand_branches:
        ref = _qualifying_ref(b)
        if ref:
            quals.append((b, ref))
    nearest = [b_ref for b_ref in quals
               if all(_is_ancestor(o_ref, b_ref[1])
                      for o_ref in quals if o_ref is not b_ref)]
    if len(nearest) == 1:
        eff = nearest[0][0]
        same_branch = [e for e in mine if e.get("branch") == eff]
        ancestor_note = (" (branch '%s' has no wiki; '%s' is its unique"
                         " nearest ancestor)" % (branch, eff))
        _map_save(branch, eff)
        branch = eff
    else:
        # Ancestry unprovable (the base advanced past the fork point —
        # the common case). Fall back to this machine's CONFIRMED mapping
        # for the same branch, validated against the current catalog.
        eff = _map_load(branch)
        if eff and any(e.get("branch") == eff for e in mine):
            same_branch = [e for e in mine if e.get("branch") == eff]
            ancestor_note = (" (branch '%s' has no wiki; using its"
                             " previously confirmed base '%s' — rerun with"
                             " --assume-branch to override)"
                             % (branch, eff))
            branch = eff
        else:
            ancestor_note = ""
else:
    ancestor_note = ""

if not same_branch:
    # A SCOPED pin whose scope contains the working path may answer the
    # BRANCH question when the branch itself has no wiki: position has
    # already validated the scope, so this cannot cross scopes, and it
    # spares the ancestor-inference round-trips on every personal-branch
    # question. A whole-repo pin NEVER shortcuts here — at the repo root
    # position is uninformative and this would silently reintroduce the
    # scope-mismatch failure on personal branches.
    if pin and prefix:
        pinned = [e for e in mine if e["key"] == pin and e.get("subfolder")
                  and (prefix == e["subfolder"].strip("/")
                       or prefix.startswith(e["subfolder"].strip("/") + "/"))]
        if len(pinned) == 1:
            e = pinned[0]
            record_binding(owner, repo, {"key": e["key"], "branch": branch,
                                         "subfolder": e.get("subfolder")})
            print("PRELUDE_RESOLVE verdict=resolved")
            print("KEY %s" % e["key"])
            print("FLAGS %s" % flags(e))
            print("REASON branch '%s' has no wiki; the pinned scoped wiki"
                  " covers the working path '%s' — using it (wiki branch"
                  " %s). Scope is position-validated; no further checks"
                  " needed." % (branch, prefix, e.get("branch")))
            raise SystemExit
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON no wiki for branch '%s' of %s/%s — check candidate"
          " branches with `git merge-base --is-ancestor <B> HEAD`; when"
          " exactly one qualifies, rerun `resolve --assume-branch <B>` and"
          " follow ITS verdict (do NOT pick a key by topic); else ask"
          % (branch, owner, repo))
    if pin and any(e["key"] == pin for e in mine):
        print("PIN %s" % pin)
    for e in mine[:8]:
        print(cand_line(e))
    for e in null_meta[:2]:
        print(cand_line(e) + "  (metadata unreadable — never auto-pick)")
    raise SystemExit

whole = [e for e in same_branch if not e.get("subfolder")]
scoped = [e for e in same_branch if e.get("subfolder")]

def boundary_match(sub):
    sub = sub.strip("/")
    return prefix == sub or prefix.startswith(sub + "/")

def emit_resolved(e, reason):
    null_gate()
    record_binding(owner, repo, e)
    print("PRELUDE_RESOLVE verdict=resolved")
    print("KEY %s" % e["key"])
    print("FLAGS %s" % flags(e))
    print("REASON %s%s" % (reason, ancestor_note))
    raise SystemExit


if prefix:
    hits = sorted((e for e in scoped if boundary_match(e["subfolder"])),
                  key=lambda e: -len(e["subfolder"]))
    if hits:
        best_len = len(hits[0]["subfolder"])
        top = [e for e in hits if len(e["subfolder"]) == best_len]
        e = unique_or_none(top)
        if e is None:
            ask_tie(top, "scoped")
        emit_resolved(e, "working path '%s' is inside scope '%s'"
                      % (prefix, e["subfolder"]))
    if whole:
        e = unique_or_none(whole)
        if e is None:
            ask_tie(whole, "whole-repo")
        emit_resolved(e, "working path '%s' is outside every scoped wiki —"
                      " the whole-repo wiki is the positive match; a pinned"
                      " scoped wiki must not override this" % prefix)
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON working path '%s' matches no scoped wiki and no"
          " whole-repo wiki exists on this branch" % prefix)
    for e in same_branch[:8]:
        print(cand_line(e))
    raise SystemExit

# Repo root.
if explicit:
    if whole:
        e = unique_or_none(whole)
        if e is None:
            ask_tie(whole, "whole-repo")
        emit_resolved(e, "target explicitly names the repo root —"
                      " whole-repo wiki")
    print("PRELUDE_RESOLVE verdict=ask")
    print("REASON target names the repo root but this branch has only"
          " scoped wikis")
    for e in same_branch[:8]:
        print(cand_line(e))
    raise SystemExit

if len(same_branch) == 1:
    emit_resolved(same_branch[0],
                  "only wiki for %s/%s@%s" % (owner, repo, branch))

if len(same_branch) == 2:
    # Implicit repo root with two wikis: the working directory carries no
    # scope preference, and a download-time pin must not silently decide.
    # Sync BOTH and let the pages that actually answer attribute the
    # interaction (whole-repo listed first when present). Federation needs
    # the cache to HOLD both — a cap below 2 would let the second sync
    # evict the first before the union is read.
    if cache_cap < 2:
        print("PRELUDE_RESOLVE verdict=ask")
        print("REASON repo root with 2 wikis but PRELUDE_MAX_CACHED_WIKIS=%d"
              " cannot hold both — ask the user which scope" % cache_cap)
        for e in same_branch[:8]:
            print(cand_line(e))
        raise SystemExit
    null_gate()
    ordered = whole + scoped
    for e in ordered:
        record_binding(owner, repo, e)
    print("PRELUDE_RESOLVE verdict=federated")
    print("KEY %s" % ordered[0]["key"])
    print("KEY2 %s" % ordered[1]["key"])
    for e in ordered:
        print("FLAGS_%s %s" % (e["key"], flags(e)))
    print("REASON repo root with %d wikis on %s/%s@%s — no positional"
          " evidence; sync both, read both indexes, attribute by pages"
          " actually used%s" % (len(same_branch), owner, repo, branch,
                                ancestor_note))
    raise SystemExit

print("PRELUDE_RESOLVE verdict=ask")
print("REASON repo root with %d wikis on this branch — too many to"
      " federate; ask the user which scope" % len(same_branch))
if pin and any(e["key"] == pin for e in same_branch):
    print("PIN %s" % pin)
for e in same_branch[:8]:
    print(cand_line(e))
PY
    local rc=$?
    rm -f "$cat_file"
    return $rc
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
PRELUDE_TARGET_PATH=""
PRELUDE_FEDERATED=0
while [ $# -gt 1 ]; do
    case "$1" in
        --key)       PRELUDE_DEFAULT_KEY="${2:?}"; shift 2 ;;
        --repo)      PRELUDE_REPO="${2:?}"; shift 2 ;;
        --branch)    PRELUDE_BRANCH="${2:?}"; shift 2 ;;
        --subfolder) PRELUDE_SUBFOLDER="${2:-}"; shift 2 ;;
        --owner)     PRELUDE_OWNER="${2:?}"; shift 2 ;;
        --repo-type) PRELUDE_REPO_TYPE="${2:?}"; shift 2 ;;
        --language)  PRELUDE_LANGUAGE="${2:?}"; shift 2 ;;
        --target-path) PRELUDE_TARGET_PATH="${2:?}"; shift 2 ;;
        --federated) PRELUDE_FEDERATED=1; shift ;;
        *) break ;;
    esac
done
# Federated calls use --key for cache LAYOUT only: stash it out of the
# telemetry env so no single wiki claims the interaction before its pages
# are actually used (attribution arrives later via `use --key ...`).
# Exported because snapshot_save reads it in a python subprocess.
export PRELUDE_FEDERATED 2>/dev/null || true
_FED_LAYOUT_KEY=""
if [ "$PRELUDE_FEDERATED" = "1" ] && [ -n "${PRELUDE_DEFAULT_KEY:-}" ]; then
    _FED_LAYOUT_KEY="$PRELUDE_DEFAULT_KEY"
    PRELUDE_DEFAULT_KEY=""
fi
export PRELUDE_DEFAULT_KEY PRELUDE_REPO PRELUDE_BRANCH PRELUDE_SUBFOLDER \
    PRELUDE_OWNER PRELUDE_REPO_TYPE PRELUDE_LANGUAGE 2>/dev/null || true
subcmd="$1"; shift
# Load the interaction's frozen identity before dispatch: commands that name
# an interaction id inherit the identity `start` recorded, so flag drift
# between the four separate processes cannot re-home the question. `start`
# itself and identity-free commands are exempt. An explicit --key alongside
# a federated snapshot stays untouched (that is the attribution channel).
case "$subcmd" in
    sync|use|search|conflict|finish)
        _snap_iid=""; _prev_arg=""; _SNAP_SUBCMD="$subcmd"
        for _a in "$@"; do
            [ "$_prev_arg" = "--interaction-id" ] && _snap_iid="$_a"
            _prev_arg="$_a"
        done
        [ -n "$_snap_iid" ] && snapshot_load "$_snap_iid"
        ;;
esac
case "$subcmd" in
    resolve) cmd_resolve "$@" ;;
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

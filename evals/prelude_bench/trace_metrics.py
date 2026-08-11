"""Extract activation/routing/usage metrics from a claude stream-json trace.

Lessons encoded (METHODOLOGY §7) + codex review fixes (CR-005/006/013/015):
- Activation = the skill SCRIPT IS EXECUTED at a shell command boundary,
  never a filename substring match (rg/cat/sed mentioning prelude.sh must
  not count). Legacy `sync.sh` (old skill) is recognized too.
- FAQ pages detected by path; the leading path component after pages/ is
  stripped only when it equals the wiki key (new keyed layout), so the
  legacy flat layout keeps `prelude-faq/...` intact.
- Usage comes from the terminal result's aggregate modelUsage when present
  (sums delegated/per-model work); falls back to the flat usage block.
- init/result presence, result subtype/is_error are surfaced so the runner
  can classify CLI failures instead of recording them as non-activations.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

# a command position: start of string or after a separator, optionally via
# an interpreter (bash/sh), then a path ending in the script name.
_EXEC_RE = re.compile(
    r"(?:^|[;&|\n]\s*|\bthen\s+|\bdo\s+)"
    r"(?:(?:bash|sh|source|\.)\s+)?"
    r"(?P<path>(?:[A-Za-z0-9_./~\"'${}-]|\\ )*?)"
    r"(?<![A-Za-z0-9_-])(?P<script>prelude\.sh|sync\.sh)"
    r"(?=[\"']?(?:\s|$))", re.M
)

_LIFECYCLE = ("start", "sync", "use", "search", "conflict", "finish",
              "list", "clean", "flush", "resolve")


def _skill_exec(cmd: str) -> Optional[str]:
    """Return the lifecycle subcommand if cmd EXECUTES the skill script."""
    for m in _EXEC_RE.finditer(cmd):
        rest = cmd[m.end():]
        sub = None
        for tok in _LIFECYCLE:
            if re.match(rf"\s+(?:\[[^\]]*\]\s+)?.*?\b{tok}\b", rest[:160]):
                sub = tok
                break
        return sub or "other"
    return None


# wiki pages read via a shell command (cat/head/sed/less/… on pages/**.md).
# Agents frequently read pages with `cat` instead of the native Read tool; a
# Read-only detector undercounts consultation badly, so count these too.
_PAGE_PATH_RE = re.compile(r"/pages/(?P<rel>[^\s\"'`;|&()]+\.md)")
# page ids the agent self-declares via `prelude.sh use --page <id>` — the
# agent's own authoritative statement of which pages it consulted.
_USE_PAGE_RE = re.compile(r"--page(?:=|\s+)[\"']?(?P<id>[^\s\"'`;|&]+)")

# Only these command heads count as CONTENT reads (observed consultation).
# `rg`/`grep`/`ls`/`echo`/`find` and bare path mentions must NOT count
# (they locate/mention a page without reading it, or read only fragments).
_READER_HEADS = ("cat", "head", "tail", "sed", "awk", "less", "more")


# shell grammar/wrapper words that are never the effective command
_SHELL_NOISE = {"then", "do", "if", "elif", "else", "while", "until", "for",
                "time", "sudo", "nice", "env", "command", "exec", "eval",
                "bash", "sh", "zsh", "xargs", "timeout", "nohup"}


def _segment_head(cmd: str, pos: int) -> str:
    """Effective command basename of the shell segment containing offset
    `pos` (skips VAR=… assignments, shell grammar words, wrappers,
    command-substitution prefixes, and absolute paths)."""
    start = max(cmd.rfind(ch, 0, pos) for ch in (";", "|", "&", "\n"))
    seg = cmd[start + 1: pos]
    for tok in seg.strip().split():
        tok = tok.lstrip("$({`'\" ")
        if tok.startswith("-"):
            continue   # a flag of a wrapper (bash -c, xargs -n1, …)
        m = re.match(r"^\w+=(.*)$", tok)
        if m:
            # assignment: the value may itself start a command substitution,
            # e.g. X=$(cat …) — process the remainder, else skip the token.
            tok = m.group(1).lstrip("$({`\"' ")
            if not tok:
                continue
        if not tok:
            continue
        base = tok.rstrip(")").rsplit("/", 1)[-1]
        if base in _SHELL_NOISE or not base:
            continue
        return base
    return ""


def _norm_page(rel: str, wiki_key: Optional[str]) -> Optional[tuple[str, bool]]:
    """Normalize a page rel-path/id to `<module>/<page>.md` form + faq flag.
    Returns None for unresolvable shell-variable rels (e.g. `$f` in a loop) —
    counting a literal variable as a page identity is worse than undercounting
    (the events ledger still records the read attempt)."""
    if "$" in rel:
        return None
    rel = rel.replace("__", "/") if ("__" in rel and "/" not in rel) else rel
    first, _, rest = rel.partition("/")
    if wiki_key and first == wiki_key and rest:
        rel = rest
    if not rel.endswith(".md"):
        rel = rel + ".md"
    return rel, rel.startswith("prelude-faq")


def _bash_page_reads(cmd: str, wiki_key: Optional[str]) -> list[tuple[str, bool]]:
    """Pages whose CONTENT this command reads (command-aware, conservative:
    only _READER_HEADS count; rg/ls/echo/path-mentions do not)."""
    out = []
    for m in _PAGE_PATH_RE.finditer(cmd):
        if _segment_head(cmd, m.start()) in _READER_HEADS:
            np = _norm_page(m.group("rel"), wiki_key)
            if np:
                out.append(np)
    # Agents commonly stash the pages dir in a shell var — `P=…/pages/<key>;
    # cat $P/gui/page-14.md` — so the `.md` read has no literal `/pages/`
    # adjacent. Catch `$VAR/<rel>.md` for any VAR assigned a pages path.
    for v, vpath in set(re.findall(r"(\w+)=([^\s;|&]*/pages/[^\s;|&]*)", cmd)):
        # the VAR may point BELOW pages/<key> (e.g. …/pages/<key>/prelude-faq)
        # — carry that suffix so the rel keeps its true module prefix.
        sub = vpath.split("/pages/", 1)[1] if "/pages/" in vpath else ""
        parts = sub.split("/")
        if wiki_key and parts and parts[0] == wiki_key:
            parts = parts[1:]
        prefix = "/".join(p for p in parts if p)
        for m in re.finditer(rf"\$\{{?{re.escape(v)}\}}?/(?P<rel>[^\s\"'`;|&()]+\.md)", cmd):
            if _segment_head(cmd, m.start()) in _READER_HEADS:
                rel = (prefix + "/" + m.group("rel")) if prefix else m.group("rel")
                np = _norm_page(rel, wiki_key)
                if np:
                    out.append(np)
    return out


def _use_report_pages(cmd: str, wiki_key: Optional[str]) -> list[tuple[str, bool]]:
    out = []
    for m in _USE_PAGE_RE.finditer(cmd):
        np = _norm_page(m.group("id"), wiki_key)
        if np:
            out.append(np)
    return out


# Reader commands whose file arguments count as SOURCE content reads when the
# command is not a wiki-page read. Mirrors _READER_HEADS conservatism: search
# commands (grep/rg/find/ls/wc) are searches/listings, not content reads.
_SRC_READ_HEADS = ("cat", "head", "tail", "sed", "awk", "less", "more")
# Operand looks like a file: has a directory separator, or a bare
# name.extension shape (relative single-segment reads like `sed -n 1p Foo.java`).
_FILEISH_RE = re.compile(r"^(?:[\w.~-]+/)*[\w.-]+\.\w{1,10}$|^(?:~|\.{1,2})?/[\w./~-]+$")


def _bash_source_paths(cmd: str) -> tuple[list[str], bool, bool]:
    """Operand-aware extraction of the file paths a shell command READS.

    Returns (paths, had_reader_segment, had_unresolved_operand). Parses each
    reader-command segment's OPERANDS: flags are skipped, sed/awk drop their
    first non-flag operand (the script/expression), redirection targets after
    `>`/`>>` are writes (skipped) while `<` sources are reads, and any `$VAR`
    operand is unresolvable — reported via the third flag, never emitted as a
    literal path. Search-only commands yield (no paths, False, False): a
    search is not a content read and must not poison attribution."""
    import shlex
    # Short flags that consume a VALUE operand (separate `-n 5` or attached
    # `-n5`), per reader head. A sed -e/-f or awk -f value also satisfies
    # the program slot. Long GNU forms are listed separately.
    _VALUED_FLAGS = {"head": {"-n", "-c"}, "tail": {"-n", "-c"},
                     "sed": {"-e", "-f"}, "awk": {"-f", "-v", "-F"}}
    _VALUED_LONG = {"head": {"--lines", "--bytes"},
                    "tail": {"--lines", "--bytes"},
                    "sed": {"--expression", "--file"},
                    "awk": {"--file"}}
    # Wiki-page dir variables (P=…/pages/<key>): a $P operand is the wiki
    # read that _bash_page_reads already counts, not an unresolved source.
    wiki_vars = {v for v, _ in re.findall(r"(\w+)=([^\s;|&]*/pages/[^\s;|&]*)", cmd)}
    paths: list[str] = []
    had_reader = False
    had_unresolved = False
    for seg in re.split(r"\|\||&&|[|;\n]", cmd):
        seg = seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            toks = seg.split()
        if not toks:
            continue
        head = toks[0].rsplit("/", 1)[-1]
        if head not in _SRC_READ_HEADS:
            continue
        script_dropped = head not in ("sed", "awk")  # sed/awk: 1st operand = program
        skip_next = False
        redirect_out = False
        seg_operands = 0  # a reader with NO file operands is a stdin filter
        seg_unresolved = False
        for tok in toks[1:]:
            if skip_next:
                skip_next = False
                continue
            if tok in (">", ">>"):
                redirect_out = True
                continue
            if redirect_out:
                redirect_out = False
                continue
            if tok == "<":
                continue  # next token is a read operand — fall through
            if tok.startswith("--"):
                name_part = tok.split("=", 1)[0]
                if name_part in _VALUED_LONG.get(head, set()):
                    if "=" not in tok:
                        skip_next = True   # value in the NEXT token
                    if head in ("sed", "awk") and name_part in ("--expression", "--file"):
                        script_dropped = True
                continue
            if tok.startswith("-") and len(tok) > 1:
                flag = tok[:2]
                if flag in _VALUED_FLAGS.get(head, set()):
                    if tok == flag:
                        skip_next = True   # separate value (-n 5)
                    # attached value (-n5, -es/foo/bar/) consumes itself
                    if head in ("sed", "awk") and flag in ("-e", "-f"):
                        script_dropped = True  # program consumed via flag
                continue
            if not script_dropped:
                script_dropped = True  # sed/awk program (bare or quoted)
                continue
            # Remaining tokens are read operands. WIKI-page operands belong
            # to the page-read accounting — but only actual wiki shapes
            # (skill pages dir, or an .md under a pages/ dir, mirroring
            # _PAGE_PATH_RE); a source dir literally named pages/
            # (src/pages/Foo.java) is a normal source read. A $VAR operand
            # is unresolvable unless it is a known wiki-dir variable; a
            # pure integer is a stray count, never a file.
            if "/skills/prelude/pages/" in tok or (
                    "/pages/" in tok and tok.endswith(".md")):
                continue
            if "$" in tok:
                var = re.match(r"^\$\{?(\w+)\}?", tok)
                if var and var.group(1) in wiki_vars:
                    continue
                seg_operands += 1
                seg_unresolved = True
                continue
            if tok.isdigit():
                continue
            seg_operands += 1
            paths.append(tok)
        if seg_operands:
            had_reader = True
            had_unresolved = had_unresolved or seg_unresolved
    return sorted(set(paths)), had_reader, had_unresolved


def _bash_has_source_search(cmd: str) -> bool:
    """True when any pipeline segment runs a search/listing command over
    NON-wiki targets — evaluated per segment, so a wiki-page read or a
    prelude.sh call elsewhere in the same command cannot suppress it."""
    for seg in re.split(r"\|\||&&|[|;\n]", cmd):
        seg = seg.strip()
        if not seg or "/pages/" in seg:
            continue
        head = seg.split(" ", 1)[0].rsplit("/", 1)[-1]
        if head in ("find", "grep", "rg", "ls", "wc"):
            return True
    return False


def _result_match_paths(text: str, cap: int = 50) -> tuple[list[str], bool]:
    """Unique matched file paths from a Grep/Glob tool_result body, plus a
    truncation flag when more than `cap` distinct paths existed (grep content
    mode repeats a path per matching line — deduplicated here)."""
    seen: dict[str, None] = {}
    truncated = False
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith(("Found ", "No files", "No matches")):
            continue
        cand = line.split(":", 1)[0] if ":" in line[:200] else line
        if "/" in cand and " " not in cand:
            if cand not in seen:
                if len(seen) >= cap:
                    truncated = True
                    continue
                seen[cand] = None
    return list(seen), truncated


def extract(jsonl_path: str, wiki_key: Optional[str] = None) -> dict[str, Any]:
    skill_invoked = False
    activation_signal = None   # "skill_tool" (native) or "prelude_sh" (body exec)
    activation_turn = None     # 1-based assistant-message index of first signal
    assistant_turns = 0
    lifecycle: list[str] = []
    wiki_pages: list[str] = []
    faq_pages: list[str] = []
    source_reads = 0
    model = None
    cli_version = None
    saw_init = saw_result = False
    result_subtype = None
    result_is_error = None
    usage_flat: dict = {}
    model_usage: dict = {}
    answer = ""
    rate: dict = {}
    n_tools = 0
    msg_usage = {"output_tokens": 0, "input_tokens": 0,
                 "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}

    pending_bash: dict[str, str] = {}   # tool_use_id -> lifecycle sub
    pending_read: dict[str, tuple] = {} # tool_use_id -> (rel, is_faq, is_wiki)
    pending_cat: dict[str, list] = {}   # tool_use_id -> [(rel, is_faq)]  cat/head reads
    pending_use: dict[str, list] = {}   # tool_use_id -> [(rel, is_faq)]  use --page reports
    pending_search: dict[str, dict] = {}  # tool_use_id -> its event dict (Grep/Glob)
    failed_results: set[str] = set()
    events: list[dict] = []             # ordered ledger: {t, kind, ref, id}
    # CR-201: stream fragments share message.id — group by it so turns,
    # usage, texts, and tool counts are per-MESSAGE, not per-fragment.
    seen_mids: dict[str, int] = {}      # msg_id -> 1-based first-seen turn index
    msg_usage_by_id: dict[str, dict] = {}
    msg_texts: dict[str, list] = {}     # msg_id -> text blocks (insertion-ordered)
    seen_tuids: set[str] = set()
    result_answer: Optional[str] = None  # verbatim result.result when present
    with open(jsonl_path, errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = ev.get("type")
            if t == "system" and ev.get("subtype") == "init":
                saw_init = True
                model = ev.get("model")
                cli_version = ev.get("claude_code_version") or ev.get("version")
            elif t == "rate_limit_event":
                ri = ev.get("rate_limit_info") or {}
                rate = {"status": ri.get("status"),
                        "resets_at": ri.get("resetsAt"),
                        "type": ri.get("rateLimitType"),
                        "utilization": ri.get("utilization")}
            elif t == "assistant":
                msg = ev.get("message") or {}
                mid = msg.get("id") or f"_noid_{len(seen_mids)}"
                if mid not in seen_mids:
                    seen_mids[mid] = len(seen_mids) + 1
                    msg_texts.setdefault(mid, [])
                assistant_turns = seen_mids[mid]
                _mu = msg.get("usage") or {}
                if _mu:
                    msg_usage_by_id[mid] = _mu   # latest fragment wins
                for blk in msg.get("content") or []:
                    if blk.get("type") == "text":
                        if (blk.get("text") or "").strip():
                            msg_texts[mid].append(blk["text"])
                        answer = blk.get("text") or answer
                    if blk.get("type") != "tool_use":
                        continue
                    name = blk.get("name")
                    inp = blk.get("input") or {}
                    tuid = blk.get("id") or ""
                    if tuid and tuid in seen_tuids:
                        continue   # fragment repeat of an already-seen block
                    if tuid:
                        seen_tuids.add(tuid)
                    n_tools += 1
                    if name == "Skill" and (inp.get("skill") or inp.get("name")) == "prelude":
                        # native activation signal — fires BEFORE the body runs
                        # prelude.sh, so it is the only signal available in the
                        # stream-kill run mode (verified 133/133 == prelude.sh).
                        skill_invoked = True
                        if activation_signal is None:
                            activation_signal = "skill_tool"
                            activation_turn = assistant_turns
                        events.append({"t": assistant_turns, "kind": "skill_tool",
                                       "ref": "prelude", "id": tuid})
                    if name == "Bash":
                        cmd = inp.get("command") or ""
                        sub = _skill_exec(cmd)
                        if sub is not None:
                            skill_invoked = True   # intent-to-invoke (see docstring)
                            if activation_signal is None:
                                activation_signal = "prelude_sh"
                                activation_turn = assistant_turns
                            pending_bash[tuid] = sub
                            events.append({"t": assistant_turns, "kind": "skill_cmd",
                                           "ref": sub, "id": tuid})
                            if sub == "use":
                                up = _use_report_pages(cmd, wiki_key)
                                if up:
                                    pending_use[tuid] = up
                        cats = _bash_page_reads(cmd, wiki_key)
                        if cats:
                            pending_cat[tuid] = cats
                            for rel, _fq in cats:
                                events.append({"t": assistant_turns, "kind": "page_read",
                                               "ref": rel, "id": tuid})
                        # Source aspects parse INDEPENDENTLY of wiki reads and
                        # lifecycle commands sharing the call: a command may
                        # cat a wiki page AND a source file.
                        # Wiki operands and wiki-dir $VARs are excluded
                        # INSIDE the parser, so a sibling wiki read can
                        # never mask an unresolved SOURCE read ($SRC) in
                        # the same command.
                        _src, _had_reader, _unres = _bash_source_paths(cmd)
                        # Per-SEGMENT search detection: a wiki read or a
                        # prelude.sh call in the same command must not
                        # suppress a genuine source search beside it.
                        _searchish = _bash_has_source_search(cmd)
                        if _src:
                            _ev = {"t": assistant_turns, "kind": "source_read",
                                   "ref": "bash", "tool": "bash",
                                   "paths": _src, "id": tuid}
                            if _unres:
                                _ev["unattributed"] = True
                            events.append(_ev)
                        elif _had_reader:
                            # A content reader ran but nothing attributable
                            # was parsed — source-level metrics must exclude
                            # this cell.
                            events.append({"t": assistant_turns,
                                           "kind": "source_read", "ref": "bash",
                                           "tool": "bash", "unattributed": True,
                                           "id": tuid})
                        elif _searchish:
                            # Search/listing only: a legitimate source_read
                            # event (legacy metric) but NOT an attribution
                            # failure — searches read no file content.
                            events.append({"t": assistant_turns,
                                           "kind": "source_read", "ref": "bash",
                                           "tool": "bash", "id": tuid})
                    elif name == "Read":
                        fp = inp.get("file_path") or ""
                        if "/skills/prelude/pages/" in fp:
                            rel = fp.split("/pages/", 1)[1]
                            first, _, rest = rel.partition("/")
                            if wiki_key and first == wiki_key and rest:
                                rel = rest
                            is_faq = "prelude-faq/" in rel or rel.startswith("prelude-faq")
                            pending_read[tuid] = (rel, is_faq, True)
                            events.append({"t": assistant_turns, "kind": "page_read",
                                           "ref": rel, "id": tuid})
                        elif "/skills/prelude/" in fp:
                            pass  # SKILL.md / config reads
                        else:
                            pending_read[tuid] = ("", False, False)
                            events.append({"t": assistant_turns, "kind": "source_read",
                                           "ref": "Read", "tool": "Read",
                                           "path": fp, "id": tuid})
                    elif name in ("Grep", "Glob"):
                        # kind stays "source_read" — changing it would change
                        # the src_reads metric semantics (methodology bump).
                        # The `tool` field lets new analyzers separate
                        # searches from content reads.
                        _ev = {"t": assistant_turns, "kind": "source_read",
                               "ref": name, "tool": name,
                               "query": inp.get("pattern") or inp.get("query") or "",
                               "id": tuid}
                        events.append(_ev)
                        pending_search[tuid] = _ev
            elif t == "user":
                msg = ev.get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):
                    for blk in content:
                        if blk.get("type") != "tool_result":
                            continue
                        _rtuid = blk.get("tool_use_id") or ""
                        if blk.get("is_error"):
                            failed_results.add(_rtuid)
                            continue
                        # Correlate Grep/Glob results back to their event so
                        # source-level metrics can see MATCHED paths, not
                        # just the query.
                        if _rtuid in pending_search:
                            _rc = blk.get("content")
                            if isinstance(_rc, list):
                                _text = "\n".join(
                                    b.get("text", "") for b in _rc
                                    if isinstance(b, dict) and b.get("type") == "text")
                            else:
                                _text = _rc if isinstance(_rc, str) else ""
                            _mp, _trunc = _result_match_paths(_text)
                            _sev = pending_search[_rtuid]
                            _sev["match_count"] = len(_mp)
                            if _mp:
                                _sev["matches"] = _mp
                            if _trunc:
                                _sev["matches_truncated"] = True
            elif t == "result":
                saw_result = True
                result_subtype = ev.get("subtype")
                result_is_error = ev.get("is_error")
                usage_flat = ev.get("usage") or usage_flat
                if ev.get("modelUsage"):
                    model_usage = ev["modelUsage"]
                # CR-209: a PRESENT result field is authoritative verbatim,
                # including the empty string.
                if "result" in ev and ev.get("result") is not None:
                    result_answer = ev["result"]
                answer = ev.get("result") or answer

    # settle correlated tool outcomes (CR-103): only successful executions
    for tuid, sub in pending_bash.items():
        if tuid not in failed_results:
            lifecycle.append(sub)
    # observed (content actually read) vs reported (self-declared via use
    # --page) are kept SEPARATE — ROUTED_observed must never credit a
    # self-report (prereg: phase2-prereg.md). wiki_pages_read stays as the
    # legacy union alias for old consumers.
    consult_via = {"read_tool": 0, "bash_cat": 0, "use_report": 0}
    observed: list[str] = []
    reported: list[str] = []
    for tuid, (rel, is_faq, is_wiki) in pending_read.items():
        if tuid in failed_results:
            continue
        if is_wiki:
            observed.append(rel)
            consult_via["read_tool"] += 1
            if is_faq:
                faq_pages.append(rel)
        else:
            source_reads += 1
    for tuid, pages in pending_cat.items():
        if tuid in failed_results:
            continue
        for rel, is_faq in pages:
            observed.append(rel)
            consult_via["bash_cat"] += 1
            if is_faq:
                faq_pages.append(rel)
    for tuid, pages in pending_use.items():
        if tuid in failed_results:
            continue
        for rel, is_faq in pages:
            reported.append(rel)
            consult_via["use_report"] += 1
            if is_faq:
                faq_pages.append(rel)
    wiki_pages = observed + reported  # legacy union
    # settle event success against correlated tool results
    for e in events:
        e["ok"] = e.pop("id", "") not in failed_results
    # Source-level rollups (P0-7): the resolved files whose CONTENT was read
    # (Read tool + parseable shell reads), and whether every content read was
    # attributable. One unattributed read → "partial": source-level retrieval
    # metrics must exclude this cell; task-level metrics remain valid.
    source_files_read: set = set()
    source_attribution = "full"
    for e in events:
        if e.get("kind") != "source_read" or not e.get("ok"):
            continue
        if e.get("path"):
            source_files_read.add(e["path"])
        for p in e.get("paths", []):
            source_files_read.add(p)
        if e.get("unattributed"):
            source_attribution = "partial"
    # final answer: the result event is authoritative; else the last
    # assistant message's text blocks (concatenated, not overwritten).
    assistant_turns = len(seen_mids)
    # CR-201: per-message aggregation of usage and texts
    for _mu in msg_usage_by_id.values():
        for _k in msg_usage:
            msg_usage[_k] += _mu.get(_k, 0) or 0
    last_texts: list = []
    for _mid, _texts in msg_texts.items():   # insertion-ordered; last non-empty wins
        if _texts:
            last_texts = _texts
    final_answer = result_answer if result_answer is not None else "\n".join(last_texts)

    # usage: prefer aggregate modelUsage (sums delegated work)
    if model_usage:
        def _s(key_a, key_b=None):
            return sum((v or {}).get(key_a, (v or {}).get(key_b, 0) if key_b else 0) or 0
                       for v in model_usage.values())
        usage = {"output_tokens": _s("outputTokens", "output_tokens"),
                 "input_tokens": _s("inputTokens", "input_tokens"),
                 "cache_read_input_tokens": _s("cacheReadInputTokens"),
                 "cache_creation_input_tokens": _s("cacheCreationInputTokens"),
                 "per_model": {k: (v or {}).get("outputTokens", 0) for k, v in model_usage.items()},
                 "source": "modelUsage"}
    elif usage_flat:
        usage = {k: usage_flat.get(k) for k in
                 ("output_tokens", "input_tokens", "cache_read_input_tokens",
                  "cache_creation_input_tokens")}
        usage["source"] = "usage"
    else:
        # no result event (e.g. activation_killed mode kills before it) — fall
        # back to summing per-assistant-message usage so cost is still counted.
        usage = {k: msg_usage[k] for k in msg_usage}
        usage["source"] = "assistant_messages"

    return {
        "skill_invoked": skill_invoked,
        "activation_signal": activation_signal,
        "activation_turn": activation_turn,
        "lifecycle": lifecycle,
        "wiki_pages_read": sorted(set(wiki_pages)),          # legacy union alias
        "wiki_pages_read_observed": sorted(set(observed)),   # content actually read
        "pages_reported": sorted(set(reported)),             # use --page self-reports
        "faq_pages_read": sorted(set(faq_pages)),
        "wiki_consulted": bool(observed or reported),
        "consult_via": consult_via,
        "source_reads": source_reads,
        "source_files_read": sorted(source_files_read),
        "source_attribution": source_attribution,
        "num_tool_calls": n_tools,
        "events": events,
        "model_resolved": model,
        "cli_version": cli_version,
        "saw_init": saw_init,
        "saw_result": saw_result,
        "result_subtype": result_subtype,
        "result_is_error": result_is_error,
        "usage": usage,
        "rate_limit": rate,
        "answer_text": final_answer,
        "answer_chars": len(final_answer or ""),
    }

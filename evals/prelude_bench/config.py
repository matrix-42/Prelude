"""Config loading + validation for the evals harness.

Pure stdlib. YAML subset parser: the config/bank files deliberately restrict
themselves to mappings, lists, and scalars with 2-space indentation — enough
structure for our schemas without a yaml dependency. Fails loudly on
anything it does not understand (better a validate error than a silent
misread).
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


# ---------------------------------------------------------------------------
# Minimal YAML subset loader
# ---------------------------------------------------------------------------

def _parse_scalar(s: str) -> Any:
    s = s.strip()
    if not s or s == "null":
        return None
    if s in ("true", "True"):
        return True
    if s in ("false", "False"):
        return False
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if re.fullmatch(r"-?\d+\.\d+", s):
        return float(s)
    return s


def _split_kv(text: str):
    """Split 'key: value' only when it is a real mapping entry (identifier
    key + colon followed by space or end-of-line). Returns None for scalars
    like URLs (http://...)."""
    m = re.match(r"^([A-Za-z_][A-Za-z0-9_\-]*)\s*:(\s+.*|)$", text)
    if not m:
        return None
    return m.group(1), (m.group(2) or "")


def _strip_comment(line: str) -> str:
    # naive but sufficient: comments only start at '#' preceded by whitespace
    # or at line start; '#' inside quotes is not used by our files.
    in_s = in_d = False
    for i, ch in enumerate(line):
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            if i == 0 or line[i - 1] in " \t":
                return line[:i]
    return line


def load_yaml(path: str) -> dict:
    """Parse the YAML subset used by evals configs/banks."""
    with open(path, encoding="utf-8") as f:
        raw = [l.rstrip("\n") for l in f]
    lines: list[tuple[int, str]] = []
    for l in raw:
        l = _strip_comment(l)
        if not l.strip():
            continue
        indent = len(l) - len(l.lstrip(" "))
        lines.append((indent, l.strip()))

    def parse_block(idx: int, indent: int) -> tuple[Any, int]:
        # list?
        if idx < len(lines) and lines[idx][0] == indent and lines[idx][1].startswith("- "):
            out_l: list[Any] = []
            while idx < len(lines) and lines[idx][0] == indent and lines[idx][1].startswith("- "):
                item = lines[idx][1][2:]
                if not item:  # "- " alone: nested block item
                    val, idx = parse_block(idx + 1, indent + 2)
                    out_l.append(val)
                    continue
                kv = _split_kv(item)
                if item.startswith("{"):  # inline map
                    out_l.append(_parse_inline_map(item))
                    idx += 1
                elif item.startswith("[") :
                    out_l.append(_parse_inline_list(item))
                    idx += 1
                elif kv is not None and not kv[1].strip():
                    # "- key:" -> map item whose first key opens a block
                    key = kv[0]
                    val, idx2 = parse_block(idx + 1, indent + 2)
                    m = {key: val}
                    idx = idx2
                    while idx < len(lines) and lines[idx][0] == indent + 2 and not lines[idx][1].startswith("- "):
                        kv2 = _split_kv(lines[idx][1])
                        if kv2 is None:
                            raise ValueError(f"{path}: bad map line {lines[idx][1]!r}")
                        if kv2[1].strip():
                            m[kv2[0]] = _parse_value(kv2[1])
                            idx += 1
                        else:
                            val2, idx = parse_block(idx + 1, indent + 4)
                            m[kv2[0]] = val2
                    out_l.append(m)
                elif kv is not None:
                    # "- key: value [more keys on following lines]"
                    m = {}
                    m[kv[0]] = _parse_value(kv[1])
                    idx += 1
                    while idx < len(lines) and lines[idx][0] == indent + 2 and not lines[idx][1].startswith("- "):
                        kv2 = _split_kv(lines[idx][1])
                        if kv2 is None:
                            raise ValueError(f"{path}: bad map line {lines[idx][1]!r}")
                        if kv2[1].strip():
                            m[kv2[0]] = _parse_value(kv2[1])
                            idx += 1
                        else:
                            val2, idx = parse_block(idx + 1, indent + 4)
                            m[kv2[0]] = val2
                    out_l.append(m)
                else:
                    out_l.append(_parse_scalar(item))
                    idx += 1
            return out_l, idx
        # map
        out: dict = {}
        while idx < len(lines) and lines[idx][0] == indent and not lines[idx][1].startswith("- "):
            line = lines[idx][1]
            kvm = _split_kv(line)
            if kvm is None:
                raise ValueError(f"{path}: cannot parse line: {line!r}")
            key, val = kvm
            if val.strip():
                out[key] = _parse_value(val)
                idx += 1
            else:
                sub, idx = parse_block(idx + 1, _next_indent(lines, idx + 1, indent))
                out[key] = sub
        return out, idx

    def _next_indent(ls, idx, parent):
        if idx < len(ls) and ls[idx][0] > parent:
            return ls[idx][0]
        return parent + 2

    def _parse_value(v: str) -> Any:
        v = v.strip()
        if v.startswith(">"):
            return ""  # folded blocks used only for notes; content ignored
        if v.startswith("["):
            return _parse_inline_list(v)
        if v.startswith("{"):
            return _parse_inline_map(v)
        return _parse_scalar(v)

    def _parse_inline_list(v: str) -> list:
        inner = v.strip()[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(x) for x in _split_top(inner)]

    def _parse_inline_map(v: str) -> dict:
        inner = v.strip()[1:-1].strip()
        m = {}
        for part in _split_top(inner):
            k, val = part.split(":", 1)
            m[k.strip()] = _parse_scalar(val)
        return m

    def _split_top(s: str) -> list[str]:
        parts, depth, cur, quote = [], 0, "", None
        for ch in s:
            if quote:
                cur += ch
                if ch == quote:
                    quote = None
                continue
            if ch in "'\"":
                quote = ch
                cur += ch
            elif ch in "[{":
                depth += 1
                cur += ch
            elif ch in "]}":
                depth -= 1
                cur += ch
            elif ch == "," and depth == 0:
                parts.append(cur)
                cur = ""
            else:
                cur += ch
        if cur.strip():
            parts.append(cur)
        return [p.strip() for p in parts]

    # Folded scalars (>) are permitted ONLY for documentation keys; anywhere
    # else they would silently corrupt data (CR-016) -> hard error.
    _FOLD_OK = ("notes",)
    filtered: list[tuple[int, str]] = []
    skip_deeper_than: Optional[int] = None
    for indent, text in lines:
        if skip_deeper_than is not None:
            if indent > skip_deeper_than:
                continue
            skip_deeper_than = None
        if text.endswith(">") or text.endswith(">-"):
            key = text.split(":", 1)[0].strip()
            if key not in _FOLD_OK:
                raise ValueError(
                    f"{path}: folded scalar under key {key!r} is not supported "
                    f"(only {_FOLD_OK}) — it would be silently dropped")
            filtered.append((indent, f"{key}: \"(folded text omitted)\""))
            skip_deeper_than = indent
            continue
        filtered.append((indent, text))
    lines = filtered

    result, idx = parse_block(0, 0)
    if idx != len(lines):
        raise ValueError(f"{path}: trailing unparsed content near {lines[idx]}")
    return result


# ---------------------------------------------------------------------------
# Study config
# ---------------------------------------------------------------------------

# Study types dispatch analysis/reporting AND the run method (see CATEGORY_RUN_PROFILE).
STUDY_TYPES = ("activation", "effectiveness", "differential")
# Legacy/alias types that RESOLVE to a canonical one — kept so old configs and old run
# manifests still load. `diversity` is not a distinct run method: it is activation
# measured over a phrasing-diversity bank (per-factor breakdown via diversity_report.py).
STUDY_TYPE_ALIASES = {"diversity": "activation"}
PROTOCOLS = ("activation", "full")   # activation = capped+killed-capable; full = uncapped
ARMS = ("skill", "noskill")   # faq_off removed: no category profile produced it (unsupported)

# --- Run method is a function of the CATEGORY, not a hand-set knob. -----------
# Single source of truth: each study type maps to exactly one canonical run
# method. Configs declare only `study.type`; mode / protocol / cap / arms are
# DERIVED from here and LOCKED (validate_study rejects any config value that
# contradicts the category's profile). This is what makes "activation can never
# silently run the expensive full way again" a structural guarantee, not a
# convention. cap:
#   "activation" = --max-turns <max_turns_activation> safety cap + stream-killable
#   "uncapped"   = no --max-turns; runs.max_turns_full must be null/absent
CATEGORY_RUN_PROFILE = {
    "activation":    {"mode": "activation_killed", "protocol": "activation", "cap": "activation", "arms": ("skill",)},
    "effectiveness": {"mode": "full",              "protocol": "full",       "cap": "uncapped",   "arms": ("skill",)},
    "differential":  {"mode": "full",              "protocol": "full",       "cap": "uncapped",   "arms": ("skill", "noskill")},
}
# Bump when the category->method mapping OR its execution semantics change; enters
# the run fingerprint so a mapping change correctly invalidates stale run dirs.
PROFILE_SEMANTICS = "profile-v1"

# Debug escape hatch (never canonical): runs.debug_profile == "full" reruns an
# activation/diversity bank UNCAPPED as (full, full-protocol) for inspection.
# It marks the run non-canonical, gets a distinct fingerprint, and must never
# produce a publishable headline (enforced in runner/analysis).
DEBUG_PROFILES = ("full",)

# Legacy map-shaped `banks:` config: fixed keys -> (kind, default protocol).
_LEGACY_BANK_KINDS = {
    "core": ("core", "activation"),
    "activation_probes": ("activation_probes", "activation"),
    "negatives": ("negatives", "activation"),
}


@dataclass(frozen=True)
class BankSpec:
    """One bank a study draws cells from. Normalized from either the legacy
    map-shaped `banks:` config or the new list shape (see bank_specs())."""
    id: str
    kind: str        # builder key: core | activation_probes | negatives | questions
    path: str        # absolute
    reps: int
    protocol: str    # activation | full
    arms: tuple = ("skill",)   # cells are expanded across these arms
    legacy: bool = False       # True = normalized from the legacy map shape


@dataclass
class Study:
    raw: dict
    local: dict
    path: str
    local_path: str

    # target/auth values come from CLI overrides > local.yaml > default. local.yaml is
    # OPTIONAL now, so these tolerate absence (validate_study reports what's still missing).
    @property
    def host(self) -> str:
        return (self.local.get("target", {}).get("host") or "http://localhost:3000").rstrip("/")

    @property
    def allowlist(self) -> list[str]:
        return [h.rstrip("/") for h in self.raw["target"]["host_allowlist"]]

    @property
    def worktree(self) -> str | None:
        return self.local.get("target", {}).get("worktree")

    @property
    def wiki_key(self) -> str | None:
        return self.local.get("target", {}).get("wiki_key")

    @property
    def skill_zip(self) -> str | None:
        return self.local.get("target", {}).get("skill_zip")

    @property
    def env_file(self) -> str | None:
        return self.local.get("auth", {}).get("env_file")

    @property
    def study_type(self) -> str:
        """Resolved category (aliases collapsed, e.g. diversity->activation).
        Falls back to legacy `phase`."""
        s = self.raw.get("study", {})
        raw = s.get("type") or s.get("phase", "activation")
        return STUDY_TYPE_ALIASES.get(raw, raw)

    @property
    def tier(self) -> str:
        """Measurement scope: smoke (indicative subset, never headline) | full
        (authoritative — runs everything; the default). `all` is a DEPRECATED
        spelling of `full`, canonicalized here so old configs stay publishable."""
        t = str(self.raw.get("runs", {}).get("tier", "full"))
        return "full" if t == "all" else t

    @property
    def debug_profile(self) -> str | None:
        """Non-canonical override (see DEBUG_PROFILES). None = canonical run."""
        v = self.raw.get("runs", {}).get("debug_profile")
        return str(v) if v else None

    @property
    def is_canonical(self) -> bool:
        return self.debug_profile is None

    @property
    def run_profile(self) -> dict:
        """The resolved run method for this study — derived from its category,
        then LOCKED. This is the authority for mode/protocol/cap/arms; configs
        never choose them. A debug_profile yields a non-canonical variant."""
        base = CATEGORY_RUN_PROFILE.get(self.study_type)
        if base is None:
            # unknown type — validate_study reports it; return a safe capped default
            base = CATEGORY_RUN_PROFILE["activation"]
        prof = dict(base)
        prof["category"] = self.study_type
        prof["canonical"] = self.is_canonical
        prof["semantics"] = PROFILE_SEMANTICS
        if self.debug_profile == "full":
            # inspect an activation bank uncapped — full protocol, NOT the old
            # (full, activation, capped) combination.
            prof.update(mode="full", protocol="full", cap="uncapped")
        prof["arms"] = tuple(prof["arms"])
        return prof

    @property
    def run_mode(self) -> str:
        """Physical run mode, derived from the category profile (not raw config)."""
        return self.run_profile["mode"]

    def bank_specs(self) -> list[BankSpec]:
        """Normalize `banks:` (legacy map OR new list) into BankSpec[].

        Legacy map shape (frozen v1 configs keep working unchanged):
            banks: {core: <path>, activation_probes: <path>, negatives: <path>}
        New list shape:
            banks: [{id, kind, path, reps, protocol}, ...]
        """
        banks = self.raw["banks"]
        runs = self.raw.get("runs", {})
        # protocol + arms are DERIVED from the category profile and locked here —
        # any contradicting config value is caught by validate_study, not obeyed.
        prof = self.run_profile
        proto, arms = prof["protocol"], prof["arms"]
        specs: list[BankSpec] = []
        if isinstance(banks, dict):
            for key, rel in banks.items():
                kind, _ = _LEGACY_BANK_KINDS.get(key, ("questions", "full"))
                reps_key = {"core": "reps_core",
                            "activation_probes": "reps_probes",
                            "negatives": "reps_negatives"}.get(key, "reps_core")
                specs.append(BankSpec(id=key, kind=kind,
                                      path=os.path.join(REPO_ROOT, rel),
                                      reps=int(runs.get(reps_key, 2)),
                                      protocol=proto, arms=arms, legacy=True))
        else:
            for b in banks:
                specs.append(BankSpec(
                    id=b["id"], kind=b.get("kind", "questions"),
                    path=os.path.join(REPO_ROOT, b["path"]),
                    reps=int(b.get("reps", runs.get("reps_core", 2))),
                    protocol=proto, arms=arms))
        return specs


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# A category maps to its preset config (methodology knobs live there; the everyday
# CLI never edits these files). `--category` selects one; `--study` names one directly.
CATEGORY_PRESETS = {
    "activation":    "evals/configs/default.yaml",
    "effectiveness": "evals/configs/effectiveness.yaml",
    "differential":  "evals/configs/differential.yaml",
}


def _deep_merge(base: dict, over: dict) -> dict:
    """Recursively merge `over` INTO a copy of `base` (over wins). Used so CLI
    overrides beat local.yaml which beats defaults."""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_study(study_path: str, *, overrides: dict | None = None,
               questions: str | None = None) -> Study:
    """Load a preset config. local.yaml is OPTIONAL now; `overrides` (from CLI) win
    over it; `questions` replaces the preset's banks with a single questions bank."""
    # Anchor a relative preset path (e.g. CATEGORY_PRESETS entries) to REPO_ROOT so the
    # harness works from ANY cwd (e.g. run from the target repo).
    if not os.path.isabs(study_path):
        study_path = os.path.join(REPO_ROOT, study_path)
    raw = load_yaml(study_path)
    local_path = os.path.join(REPO_ROOT, "evals", "local", "local.yaml")
    local = load_yaml(local_path) if os.path.exists(local_path) else {}
    if overrides:                         # precedence: CLI overrides > local.yaml > default
        local = _deep_merge(local, {k: v for k, v in overrides.items() if v is not None
                                    or isinstance(v, dict)})
    if questions:                         # --questions FILE -> one generic questions bank
        raw["banks"] = [{"id": "questions", "kind": "questions", "path": questions,
                         "reps": int(raw.get("runs", {}).get("reps_core", 2))}]
    return Study(raw=raw, local=local, path=study_path, local_path=local_path)


_AUTH_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


def _read_key_from_file(path: str, keys) -> tuple[str, str] | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                for k in keys:
                    if line.startswith(k + "="):
                        v = line.split("=", 1)[1].strip().strip('\'"')
                        if v:
                            return k, v
    except OSError:
        pass
    return None


def resolve_auth(study: "Study") -> tuple[str, str, str]:
    """Resolve the LLM credential the way Prelude itself does. Returns
    (env_var_name, secret, non_secret_source_label). The secret is NEVER logged;
    only the source label goes into artifacts. Precedence:
      1. ANTHROPIC_API_KEY in the process env
      2. CLAUDE_CODE_OAUTH_TOKEN in the process env
      3. either key in study.env_file (--env-file)
      4. either key in the harness repo's root .env.local
      5. else fail closed."""
    for k in _AUTH_KEYS:
        if os.environ.get(k):
            return k, os.environ[k], f"process env ${k}"
    if study.env_file:
        hit = _read_key_from_file(study.env_file, _AUTH_KEYS)
        if hit:
            return hit[0], hit[1], f"env_file:{os.path.basename(study.env_file)}"
    hit = _read_key_from_file(os.path.join(REPO_ROOT, ".env.local"), _AUTH_KEYS)
    if hit:
        return hit[0], hit[1], "repo .env.local"
    raise SystemExit("no credential resolved — set ANTHROPIC_API_KEY or "
                     "CLAUDE_CODE_OAUTH_TOKEN in the env, via --env-file, or in the "
                     "repo's .env.local")


def validate_study(study: Study) -> list[str]:
    """Return a list of human-readable problems (empty = valid)."""
    problems: list[str] = []
    # host allowlist — the pollution firewall
    if study.host not in study.allowlist:
        problems.append(
            f"target.host {study.host!r} is NOT in host_allowlist {study.allowlist} "
            "— evals must only ever run against the local instance."
        )
    try:
        specs = study.bank_specs()
        if not specs:
            problems.append("banks: empty — a study needs at least one bank")
        for spec in specs:
            if not os.path.exists(spec.path):
                problems.append(f"bank {spec.id}: missing file {spec.path}")
            if spec.protocol not in PROTOCOLS:
                problems.append(f"bank {spec.id}: bad protocol {spec.protocol!r}")
            if not spec.arms:
                problems.append(f"bank {spec.id}: arms must be a nonempty list")
            if len(set(spec.arms)) != len(spec.arms):
                problems.append(f"bank {spec.id}: duplicate arms {spec.arms} "
                                "(would collide on cell identity)")
            for a in spec.arms:
                if a not in ARMS:
                    problems.append(f"bank {spec.id}: unknown arm {a!r} (valid: {ARMS})")
    except Exception as e:  # noqa: BLE001
        problems.append(f"banks: malformed ({e})")
    # --- category is the single source of truth; enforce canonicalization ----
    sblock = study.raw.get("study", {})
    stype, phase = sblock.get("type"), sblock.get("phase")
    if stype is None and phase is None:
        problems.append(f"study.type is required (one of {STUDY_TYPES}); "
                        "run method is derived from it")
    elif stype is None and phase is not None:
        # legacy phase-only config: accepted as a DEPRECATED alias (study_type resolves it)
        if phase not in STUDY_TYPES and phase not in STUDY_TYPE_ALIASES:
            problems.append(f"legacy study.phase {phase!r} is not a known type/alias")
    elif stype not in STUDY_TYPES and stype not in STUDY_TYPE_ALIASES:
        problems.append(f"study.type must be one of {STUDY_TYPES} "
                        f"(or a legacy alias {tuple(STUDY_TYPE_ALIASES)}), got {stype!r}")
    if stype is not None and phase is not None and phase != stype:
        problems.append(f"study.phase {phase!r} != study.type {stype!r} — phase is a legacy "
                        "alias only; make them equal or drop phase")
    dp = study.debug_profile
    if dp is not None and dp not in DEBUG_PROFILES:
        problems.append(f"runs.debug_profile must be one of {DEBUG_PROFILES}, got {dp!r}")
    if study.study_type in STUDY_TYPES:
        prof = study.run_profile   # resolved profile — already accounts for debug_profile
        runs = study.raw.get("runs", {})
        # Hand-set mode/protocol/arms must MATCH the resolved run method — checked even
        # in debug (so `runs.mode: garbage` or a contradictory declaration is still
        # rejected; debug changes the resolved profile, not the right to reject bad input).
        raw_mode = runs.get("mode")
        if raw_mode is not None and raw_mode != prof["mode"]:
            hint = ("" if not study.is_canonical else
                    " — run method is derived from the category; drop runs.mode, or set "
                    "runs.debug_profile for a non-canonical run")
            problems.append(f"runs.mode {raw_mode!r} does not match the resolved run "
                            f"method {prof['mode']!r} for category {study.study_type!r}{hint}")
        raw_banks = study.raw.get("banks", {})
        if isinstance(raw_banks, list):
            for b in raw_banks:
                if "protocol" in b and b["protocol"] != prof["protocol"]:
                    problems.append(f"bank {b.get('id')}: protocol {b['protocol']!r} does not match "
                                    f"the resolved protocol {prof['protocol']!r} for {study.study_type!r}")
                if "arms" in b and tuple(b["arms"]) != prof["arms"]:
                    problems.append(f"bank {b.get('id')}: arms {tuple(b['arms'])} do not match "
                                    f"the resolved arms {prof['arms']} for {study.study_type!r}")
        # The turn cap is a function of the CANONICAL category, not the resolved
        # profile: the cap knob is a config-level requirement of the category, and a
        # debug_profile changes HOW the study runs (e.g. `full` runs an activation bank
        # uncapped) WITHOUT removing that requirement — so validate the knobs against
        # the canonical cap or `--debug-profile full` would wrongly reject the activation
        # preset's required max_turns_activation (CR-102). Reject a mismatched value for
        # the applicable knob AND any non-null opposite-profile knob (CR-004).
        canon_cap = CATEGORY_RUN_PROFILE[study.study_type]["cap"]
        mtf = runs.get("max_turns_full")
        mta = runs.get("max_turns_activation")
        if canon_cap == "uncapped":
            if mtf is not None:
                problems.append(f"category {study.study_type!r} is uncapped: runs.max_turns_full "
                                f"must be null/absent, got {mtf!r}")
            if mta is not None:
                problems.append(f"category {study.study_type!r} is uncapped: runs.max_turns_activation "
                                f"does not apply — drop it, got {mta!r}")
        else:  # canonical cap == "activation"
            if isinstance(mta, bool) or not isinstance(mta, int) or mta <= 0:
                problems.append(f"category {study.study_type!r} is capped: "
                                f"runs.max_turns_activation must be a positive integer, got {mta!r}")
            if mtf is not None:
                problems.append(f"category {study.study_type!r} is capped (activation): "
                                f"runs.max_turns_full does not apply — drop it, got {mtf!r}")
    if study.tier not in ("smoke", "full"):   # 'all' is canonicalized to 'full' by Study.tier
        problems.append(f"runs.tier must be smoke|full (all = deprecated alias of full), "
                        f"got {study.raw.get('runs', {}).get('tier')!r}")
    # worktree must resolve to a real dir; run_study installs the skill there (no
    # pre-install requirement any more). skill_zip: if EXPLICITLY set it must exist;
    # if None, run_study auto-downloads it — not a validation error.
    wt = study.worktree
    if not wt:
        problems.append("worktree unresolved — run from the target repo, pass --worktree, "
                        "or set it in local.yaml")
    elif not os.path.isdir(wt):
        problems.append(f"worktree {wt}: not a directory")
    if study.skill_zip and not os.path.exists(study.skill_zip):
        problems.append(f"skill_zip missing: {study.skill_zip}")
    try:                                  # auth: resolvable credential (env / --env-file / repo .env.local)
        resolve_auth(study)
    except SystemExit as e:
        problems.append(str(e))
    ga = study.raw.get("pollution_guard", {}).get("analytics_enabled")
    if str(ga) != "0":
        problems.append("pollution_guard.analytics_enabled must be \"0\"")
    # --- runtime-required config, validated NOW (not after skill install / network) ---
    runs = study.raw.get("runs", {})
    model = study.raw.get("model", {})
    if not model.get("id"):
        problems.append("model.id is required")
    if not isinstance(model.get("cli_flags", []), list):
        problems.append("model.cli_flags must be a list")
    for k in ("seed", "timeout_seconds", "rate_limit_margin_seconds"):
        v = runs.get(k)
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            problems.append(f"runs.{k} must be a non-negative integer, got {v!r}")
    if not study.raw.get("output", {}).get("runs_dir"):
        problems.append("output.runs_dir is required")

    def _pos_int(v) -> bool:                       # reject bool (a bool IS an int) + non-int + <= 0
        return isinstance(v, int) and not isinstance(v, bool) and v > 0

    # runs.limit is operational (never publishable) but must still be a real positive
    # int — negative slices silently drop the LAST cell, bools/strings coerce (CR-002).
    lim = runs.get("limit")
    if lim is not None and not _pos_int(lim):
        problems.append(f"runs.limit must be a positive integer (or absent), got {lim!r}")
    # reps must be validated on the RAW value: BankSpec coerces with int(), which would
    # otherwise mask reps: true -> 1, reps: 2.9 -> 2, reps: '2' -> 2 (CR-003).
    raw_banks = study.raw.get("banks", {})
    if isinstance(raw_banks, dict):
        for rk in ("reps_core", "reps_probes", "reps_negatives"):
            if rk in runs and not _pos_int(runs[rk]):
                problems.append(f"runs.{rk} must be a positive integer, got {runs[rk]!r}")
    elif isinstance(raw_banks, list):
        for b in raw_banks:
            if "reps" in b and not _pos_int(b["reps"]):
                problems.append(f"bank {b.get('id')}: reps must be a positive integer, got {b['reps']!r}")
        if "reps_core" in runs and not _pos_int(runs["reps_core"]):
            problems.append(f"runs.reps_core must be a positive integer, got {runs['reps_core']!r}")
    try:
        from .planner import BUILDERS
        for spec in study.bank_specs():
            if spec.kind not in BUILDERS:
                problems.append(f"bank {spec.id}: unknown kind {spec.kind!r} (known: {sorted(BUILDERS)})")
    except Exception:  # noqa: BLE001
        pass
    # --- category-specific bank shape: a MEASUREMENT effectiveness run needs labeled
    # positives (else the analyzer reports 0/0). An operational --limit run is exempt
    # (it's plumbing, not a measurement). ---
    if study.study_type == "effectiveness" and runs.get("limit") is None:
        pos = 0
        try:
            for spec in study.bank_specs():
                bank = load_yaml(spec.path) if os.path.exists(spec.path) else {}
                for q in bank.get("questions", []):
                    if q.get("label") == "synthesis_required" and q.get("target_page"):
                        pos += 1
        except Exception:  # noqa: BLE001
            pos = -1
        if pos == 0:
            problems.append("effectiveness study: no question labelled 'synthesis_required' "
                            "with a target_page — the analyzer would report 0/0")
    return problems


def validate_banks(study: "Study") -> list[str]:
    """Structural bank validation shared by validate.py and run.py (CR-012).
    Bank-kind-aware (framework cross-check): validates whatever banks the
    study declares; enforces globally-unique cell ids across all of them."""
    from .config import load_yaml as _ly  # self-import safe at runtime
    problems: list[str] = []
    seen_ids: set[str] = set()

    def _uniq(cid: str):
        if cid in seen_ids:
            problems.append(f"duplicate id {cid}")
        seen_ids.add(cid)

    for spec in study.bank_specs():
        try:
            bank = _ly(spec.path)
        except Exception as e:  # noqa: BLE001
            problems.append(f"bank {spec.id}: parse failure: {e}")
            continue
        if spec.kind == "activation_probes":
            for i in bank.get("intents", []):
                if len(i.get("phrasings", [])) < 2:
                    problems.append(f"probe intent {i.get('id')}: needs >=2 phrasings")
                for ph in i.get("phrasings", []):
                    _uniq(f"probe:{ph.get('id')}")
                    if not ph.get("text"):
                        problems.append(f"probe:{ph.get('id')}: empty text")
        else:
            prefix = {"core": "core", "negatives": "neg"}.get(
                spec.kind, bank.get("prefix", spec.id))
            for q in bank.get("questions", []):
                cid = f"{prefix}:{q.get('id')}"
                _uniq(cid)
                if not q.get("text"):
                    problems.append(f"{cid}: empty text")
                if spec.kind == "negatives" and q.get("expect_activation") is not False:
                    problems.append(f"{cid}: expect_activation must be false")
                tier = q.get("tier")
                if tier is not None and tier not in ("smoke", "full"):
                    problems.append(f"{cid}: bad tier {tier!r}")
            for q in bank.get("diagnostics", []):
                _uniq(f"diag:{q.get('id')}")
    return problems

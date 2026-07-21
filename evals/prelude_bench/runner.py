"""Execute plan cells against the local Prelude instance.

Codex-review hardened (CR-001..011,014):
- The INSTALLED skill is byte-verified against the frozen zip, and its
  effective PRELUDE_SOURCE / PRELUDE_DEFAULT_KEY must match the validated
  study host/key — the firewall guards what the agent will actually call.
- OAuth token is read from the env file, injected into the child env only,
  and every byte written to disk passes through an exact-secret redactor.
- Nonzero exit / missing init/result / error results are classified as
  infra_error, never as a quiet non-activation.
- Timeout kills the whole process group; fresh HOME removed in finally.
- manifest/plan writes are atomic; resume verifies a study fingerprint.
- Persistent rate-limit rejection pauses the STUDY (exit, resumable),
  never burns through the remaining plan.
- Delegation is disabled for capped phase-1 cells (--disallowedTools).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import selectors
import signal
import subprocess
import tempfile
import time
import urllib.request
import urllib.parse
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from . import trace_metrics
from .config import REPO_ROOT, Study, sha256_file, resolve_auth
from .planner import Cell, build_plan, plan_dicts, plan_summary


class StudyPaused(SystemExit):
    """Raised to stop the study cleanly (resumable) on persistent walls."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _git(args: list[str], cwd: str) -> str:
    try:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                              text=True, timeout=30).stdout.strip()
    except Exception:  # noqa: BLE001
        return "unknown"


def _atomic_json(path: str, obj) -> None:
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _wiki_revision(study: Study) -> str:
    url = f"{study.host}/api/wiki/lookup/list/{study.wiki_key}"
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            d = json.loads(r.read().decode())
        return f"{d.get('revision')}|{d.get('generated_at')}"
    except Exception as e:  # noqa: BLE001
        return f"unreachable:{e.__class__.__name__}"


# Auth resolution moved to config.resolve_auth (env / --env-file / repo .env.local,
# returning the env-var NAME + secret + a non-secret source label).


# ---------------------------------------------------------------------------
# Skill installation verification (CR-001/CR-002)
# ---------------------------------------------------------------------------

def verify_installed_skill(study: Study) -> dict:
    """Byte-verify the installed skill against the frozen zip and check its
    effective binding. Returns provenance dict; raises SystemExit on any
    mismatch."""
    skill_dir = os.path.join(study.worktree, ".claude", "skills", "prelude")
    problems: list[str] = []
    tree_hash = hashlib.sha256()
    with zipfile.ZipFile(study.skill_zip) as z:
        for info in sorted(z.infolist(), key=lambda i: i.filename):
            if info.is_dir():
                continue
            rel = info.filename
            rel = rel.split("/", 1)[1] if rel.startswith("prelude/") else rel
            installed = os.path.join(skill_dir, rel)
            if not os.path.exists(installed):
                problems.append(f"installed skill missing file: {rel}")
                continue
            zdata = z.read(info)
            with open(installed, "rb") as f:
                idata = f.read()
            if zdata != idata:
                problems.append(f"installed skill differs from frozen zip: {rel}")
            tree_hash.update(rel.encode())
            tree_hash.update(hashlib.sha256(idata).digest())
    # effective binding
    source = key = None
    cfg = os.path.join(skill_dir, "config.env")
    if os.path.exists(cfg):
        with open(cfg, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line.startswith("PRELUDE_SOURCE="):
                    source = line.split("=", 1)[1].strip().strip("'\"")
                elif line.startswith("PRELUDE_DEFAULT_KEY="):
                    key = line.split("=", 1)[1].strip().strip("'\"")
    if source is None:
        problems.append("installed skill config.env: PRELUDE_SOURCE not found")
    elif source.rstrip("/") not in study.allowlist:
        problems.append(f"skill PRELUDE_SOURCE {source!r} not in host allowlist "
                        f"{study.allowlist} — refusing (pollution firewall)")
    elif source.rstrip("/") != study.host:
        problems.append(f"skill PRELUDE_SOURCE {source!r} != study host {study.host!r}")
    if not key:
        problems.append("installed skill config.env: PRELUDE_DEFAULT_KEY missing "
                        "(unbound skill could resolve a different wiki)")
    elif key != study.wiki_key:
        problems.append(f"skill PRELUDE_DEFAULT_KEY {key!r} != study wiki_key")
    if problems:
        raise SystemExit("skill verification failed:\n  - " + "\n  - ".join(problems))
    return {"installed_tree_sha256": tree_hash.hexdigest(),
            "effective_source": source, "effective_key": key}


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Skill preparation: resolve (explicit / cached-on-resume / download once),
# validate, cache by content sha, and install atomically without clobbering a
# user-managed skill.
# ---------------------------------------------------------------------------

_SKILL_CACHE = os.path.join(REPO_ROOT, "evals", "local", "cache", "skills")
_EVAL_MARKER = ".eval-managed"


def _assert_zip_safe(zf: zipfile.ZipFile) -> None:
    """Reject path traversal, absolute paths, and symlinks BEFORE extraction."""
    for info in zf.infolist():
        name = info.filename
        parts = name.replace("\\", "/").split("/")
        if os.path.isabs(name) or name.startswith("/") or ".." in parts:
            raise SystemExit(f"unsafe skill-zip member (traversal/absolute): {name!r}")
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise SystemExit(f"unsafe skill-zip member (symlink): {name!r}")


def _download_skill_zip(study: Study) -> str:
    """Download the skill package for study.wiki_key from the ALLOWLISTED host,
    validate it, and cache it by content sha under evals/local/cache/skills/."""
    host = study.host
    if host not in study.allowlist:
        raise SystemExit(f"skill download refused: host {host!r} not in allowlist "
                         "(pollution firewall)")
    if not study.wiki_key:
        raise SystemExit("skill download refused: wiki_key unresolved (pass --wiki-key)")
    url = (f"{host}/api/wiki/skill-package/{urllib.parse.quote(study.wiki_key)}"
           f"?server_url={urllib.parse.quote(host, safe='')}")
    os.makedirs(_SKILL_CACHE, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=_SKILL_CACHE, suffix=".tmp")
    try:
        with urllib.request.urlopen(url, timeout=60) as resp:  # noqa: S310 (allowlisted local host)
            data = resp.read()
        os.write(fd, data); os.close(fd); fd = None
        with zipfile.ZipFile(tmp) as zf:
            _assert_zip_safe(zf)
        sha = hashlib.sha256(data).hexdigest()
        final = os.path.join(_SKILL_CACHE, sha + ".zip")
        if not os.path.exists(final):
            os.replace(tmp, final); tmp = None
        return final
    finally:
        if fd is not None:
            os.close(fd)
        if tmp and os.path.exists(tmp):
            os.remove(tmp)


def _skill_matches_zip(dest: str, zip_path: str) -> bool:
    """True iff the tree at dest EXACTLY equals the zip (prelude/ prefix stripped) —
    same bytes AND no extra files (an extra user file makes it 'foreign', not a match,
    so install refuses instead of silently deleting it). The eval marker is ignored."""
    try:
        want: set[str] = set()
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = info.filename
                rel = rel.split("/", 1)[1] if rel.startswith("prelude/") else rel
                want.add(rel)
                p = os.path.join(dest, rel)
                if not os.path.exists(p):
                    return False
                with open(p, "rb") as f:
                    if f.read() != zf.read(info):
                        return False
        # reject EXTRA files present in dest but not in the zip (marker excluded)
        for root, _dirs, files in os.walk(dest):
            for fn in files:
                if fn == _EVAL_MARKER and root == dest:
                    continue
                rel = os.path.relpath(os.path.join(root, fn), dest)
                if rel not in want:
                    return False
    except Exception:  # noqa: BLE001
        return False
    return True


def resolve_skill_zip(study: Study, *, resume_sha: str | None = None) -> str:
    """Explicit --skill-zip/local.yaml wins; on resume reuse the cached sha (never
    redownload); otherwise download once and freeze the bytes."""
    if study.skill_zip:
        return study.skill_zip
    if resume_sha:
        cached = os.path.join(_SKILL_CACHE, resume_sha + ".zip")
        if not os.path.exists(cached):
            raise SystemExit(f"resume: cached skill {resume_sha[:12]} missing from {_SKILL_CACHE}")
        return cached
    return _download_skill_zip(study)


def install_skill(study: Study, zip_path: str) -> None:
    """Atomically install into <worktree>/.claude/skills/prelude. Replaces an existing
    skill ONLY if it is eval-managed or already byte-identical; a foreign
    (user-managed, differing) skill is a hard error — never clobbered."""
    dest = os.path.join(study.worktree, ".claude", "skills", "prelude")
    if os.path.isdir(dest):
        managed = os.path.exists(os.path.join(dest, _EVAL_MARKER))
        if not managed and not _skill_matches_zip(dest, zip_path):
            raise SystemExit(
                f"{dest} exists, is not eval-managed, and differs from the skill under "
                "test — refusing to overwrite a user-managed skill; move it aside first.")
    # Build the new tree in a temp dir FIRST; only swap once it is complete (so a
    # failure mid-extract can't leave the worktree without a skill).
    tmp = dest + ".tmp-install"
    if os.path.exists(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp)
    with zipfile.ZipFile(zip_path) as zf:
        _assert_zip_safe(zf)
        for info in zf.infolist():
            if info.is_dir():
                continue
            rel = info.filename
            rel = rel.split("/", 1)[1] if rel.startswith("prelude/") else rel
            outp = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(outp), exist_ok=True)
            with zf.open(info) as src, open(outp, "wb") as dst:
                shutil.copyfileobj(src, dst)
            if (info.external_attr >> 16) & 0o111:          # preserve exec bit (scripts)
                os.chmod(outp, os.stat(outp).st_mode | 0o755)
    with open(os.path.join(tmp, _EVAL_MARKER), "w") as f:
        f.write("installed by the evals harness\n")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.isdir(dest):        # remove the old tree only now that the new one is fully built
        shutil.rmtree(dest)
    os.replace(tmp, dest)


# ---------------------------------------------------------------------------
# Target resolution: fill worktree + wiki_key from git + the catalog when absent.
# Everyday UX: cd into the TARGET repo, run the harness. Ambiguity -> --wiki-key.
# ---------------------------------------------------------------------------

def _git_out(args: list[str], cwd: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


def _owner_repo_from_remote(url: str) -> tuple[str | None, str | None]:
    u = url.strip().rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    parts = u.replace(":", "/").split("/")   # git@host:o/r and https://host/o/r both work
    return (parts[-2], parts[-1]) if len(parts) >= 2 and parts[-2] and parts[-1] else (None, None)


def resolve_target(study: Study) -> None:
    """Fill study.local target.worktree + wiki_key when absent. worktree defaults to
    the git root of the cwd; wiki_key is auto-selected ONLY on a unique owner/repo +
    exact-branch catalog match — zero/multiple/detached/scoped-ambiguous -> require
    --wiki-key. Explicit values (CLI/local.yaml) are left untouched."""
    tgt = study.local.setdefault("target", {})
    wt = study.worktree or _git_out(["rev-parse", "--show-toplevel"], os.getcwd())
    if wt:
        tgt["worktree"] = wt
    if study.wiki_key:
        return
    if not wt:
        return   # no worktree + no --wiki-key; validate_study reports it
    owner, repo = _owner_repo_from_remote(_git_out(["remote", "get-url", "origin"], wt))
    branch = _git_out(["rev-parse", "--abbrev-ref", "HEAD"], wt)
    if not owner or not repo or branch in ("", "HEAD"):
        raise SystemExit("cannot auto-resolve wiki_key (no origin remote / detached HEAD) "
                         "— pass --wiki-key")
    host = study.host
    if host not in study.allowlist:
        raise SystemExit(f"catalog fetch refused: host {host!r} not in allowlist")
    try:
        with urllib.request.urlopen(f"{host}/api/wiki/lookup/list", timeout=20) as r:  # noqa: S310
            wikis = json.load(r).get("wikis", [])
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"cannot fetch wiki catalog from {host}: {e} — pass --wiki-key")
    match = [w for w in wikis if w.get("owner", "").lower() == owner.lower()
             and w.get("repo", "").lower() == repo.lower()]
    exact = [w for w in match if w.get("branch") == branch]
    if len(exact) == 1:
        tgt["wiki_key"] = exact[0]["key"]
        return
    cands = sorted({w.get("key") for w in (exact or match)})
    raise SystemExit(f"wiki_key not uniquely resolvable for {owner}/{repo}@{branch} "
                     f"(candidates: {cands or 'none'}) — pass --wiki-key")


def _catalog_entry(study: Study) -> dict:
    """The catalog row for study.wiki_key (has the split owner/repo/branch/... fields)."""
    with urllib.request.urlopen(f"{study.host}/api/wiki/lookup/list", timeout=20) as r:  # noqa: S310
        wikis = json.load(r).get("wikis", [])
    e = next((w for w in wikis if w.get("key") == study.wiki_key), None)
    if e is None:
        raise SystemExit(f"wiki_key {study.wiki_key!r} not found in the catalog on {study.host}")
    return e


def _wiki_generated_commit(study: Study) -> tuple[str | None, dict]:
    """The target-repo commit the wiki was generated from (bootstrap git.commit_sha)."""
    e = _catalog_entry(study)
    q = urllib.parse.urlencode({
        "owner": e.get("owner", ""), "repo": e.get("repo", ""),
        "repo_type": e.get("repo_type", ""), "language": e.get("language", ""),
        "branch": e.get("branch", ""), "subfolder": e.get("subfolder", "") or "",
    })
    with urllib.request.urlopen(f"{study.host}/api/wiki/bootstrap?{q}", timeout=30) as r:  # noqa: S310
        d = json.load(r) or {}
    git = d.get("git") or {}
    return git.get("commit_sha"), {"wiki_revision": d.get("revision"),
                                   "wiki_branch": e.get("branch"),
                                   "wiki_generated_at": git.get("generated_at")}


def check_source_alignment(study: Study, allow_drift: bool) -> dict:
    """Fail-closed unless the worktree HEAD == the wiki's generated commit and the
    worktree is clean. --allow-source-drift may proceed but the result is non-publishable."""
    wt = study.worktree
    head = _git_out(["rev-parse", "HEAD"], wt)
    dirty = bool(_git_out(["status", "--porcelain"], wt))
    wiki_commit, meta = _wiki_generated_commit(study)
    aligned = bool(head) and head == wiki_commit and not dirty
    info = {"worktree_head": head, "wiki_commit": wiki_commit, "worktree_dirty": dirty,
            "source_aligned": aligned, **meta}
    if not aligned and not allow_drift:
        why = "dirty worktree" if dirty else f"HEAD {head[:12]} != wiki commit {str(wiki_commit)[:12]}"
        raise SystemExit(f"source not aligned ({why}) — check out the wiki's commit + clean "
                         "the tree, or pass --allow-source-drift to run NON-publishably")
    info["drift_allowed"] = bool(allow_drift and not aligned)
    return info


# ---------------------------------------------------------------------------
# Provenance / fingerprint (CR-003)
# ---------------------------------------------------------------------------

# Bump when extract()'s SEMANTICS change (what counts as consultation etc.).
# Part of the fingerprint so a resumed run can't silently mix eras.
EXTRACTOR_SEMANTICS = "v3-observed-reported-msgid"


def study_fingerprint(study: Study) -> str:
    h = hashlib.sha256()
    for p in (study.path, study.local_path,
              *(spec.path for spec in study.bank_specs())):
        # local.yaml is OPTIONAL now — hash "absent" instead of crashing when missing.
        h.update((sha256_file(p) if os.path.exists(p) else f"absent:{os.path.basename(p)}").encode())
    h.update(study.raw["model"]["id"].encode())
    # skill_zip + worktree are resolved before this is called in run_study; guard None
    # defensively so a stray pre-resolution call degrades instead of crashing.
    h.update((sha256_file(study.skill_zip) if study.skill_zip and os.path.exists(study.skill_zip)
              else "no-skill-zip").encode())
    h.update((_git(["rev-parse", "HEAD"], study.worktree) if study.worktree
              else "no-worktree").encode())
    h.update(EXTRACTOR_SEMANTICS.encode())
    h.update(study.tier.encode())
    h.update(f"limit={study.raw.get('runs', {}).get('limit')}".encode())   # limited run != full run
    # Resolved run method (derived from category, not the raw config text) — so a
    # change to CATEGORY_RUN_PROFILE in code correctly invalidates stale run dirs
    # even though the config file bytes are unchanged. (CR: resume identity.)
    prof = study.run_profile
    h.update("|".join([
        str(prof["category"]), str(prof["mode"]), str(prof["protocol"]),
        str(prof["cap"]), ",".join(prof["arms"]), str(prof["semantics"]),
        "canonical" if prof["canonical"] else "debug",
    ]).encode())
    return h.hexdigest()


def write_manifest(study: Study, run_dir: str, cells: list[Cell],
                   skill_prov: dict, *, alignment: dict | None = None,
                   auth: dict | None = None) -> dict:
    alignment = alignment or {}
    auth = auth or {}
    harness_dirty = bool(_git(["status", "--porcelain"], REPO_ROOT))
    # Static publishability inputs. Analysis ADDITIONALLY requires complete coverage
    # and a stable wiki-revision bracket before a run counts as a headline.
    reasons: list[str] = []
    if not study.is_canonical:
        reasons.append("debug_profile run")
    if alignment and not alignment.get("source_aligned", False):
        reasons.append("worktree not aligned to the wiki's generated commit")
    if harness_dirty:
        reasons.append("harness tree dirty")
    # Measurement axis: only a FULL, un-limited run can be authoritative. A smoke
    # (indicative subset) or a --limit (operational/debug) run is never a headline.
    _limit = study.raw.get("runs", {}).get("limit")
    if study.tier != "full":
        reasons.append(f"indicative tier ({study.tier}) — not authoritative")
    if _limit is not None:
        reasons.append(f"operational --limit {_limit} run — not a measurement")
    manifest = {
        "run_id": os.path.basename(run_dir),
        "created_at": _now(),
        "methodology_version": study.raw["study"]["methodology_version"],
        "phase": study.raw["study"].get("phase", study.study_type),
        "study_type": study.study_type,
        "run_profile": study.run_profile,     # resolved (mode/protocol/cap/arms/…)
        "canonical": study.is_canonical,       # False = debug-profile run, never a headline
        "publishable": not reasons,            # static verdict; analysis ANDs coverage+bracket
        "publishable_reasons": reasons,
        "tier": study.tier,
        "limit": study.raw.get("runs", {}).get("limit"),
        "extractor_semantics": EXTRACTOR_SEMANTICS,
        "study_fingerprint": study_fingerprint(study),
        "harness_git_sha": _git(["rev-parse", "HEAD"], REPO_ROOT),
        "harness_dirty": harness_dirty,
        "target_repo_sha": _git(["rev-parse", "HEAD"], study.worktree),
        "source_alignment": alignment,         # worktree HEAD vs wiki commit, dirty, drift
        "auth": {"var": auth.get("var"), "source": auth.get("source")},  # NEVER the secret
        "allow_source_drift": bool(study.raw.get("runs", {}).get("allow_source_drift")),
        "model_requested": study.raw["model"]["id"],
        "wiki_key": study.wiki_key,
        "wiki_revision_at_start": _wiki_revision(study),
        "skill_zip_sha256": sha256_file(study.skill_zip),
        **skill_prov,
        "bank_sha256": {spec.id: sha256_file(spec.path)
                        for spec in study.bank_specs()},
        "seed": study.raw["runs"]["seed"],
        "plan": plan_summary(cells),
        "host": study.host,
    }
    _atomic_json(os.path.join(run_dir, "manifest.json"), manifest)
    _atomic_json(os.path.join(run_dir, "plan.json"), plan_dicts(cells))
    return manifest


# ---------------------------------------------------------------------------
# Cell execution
# ---------------------------------------------------------------------------

def _cell_dir(run_dir: str, cell: Cell) -> str:
    """Cell identity is (qid, rep, arm). The default skill arm keeps the
    legacy two-level path so existing capsules stay resumable/analyzable;
    other arms nest one level deeper."""
    safe = cell.qid.replace(":", "_")
    if getattr(cell, "arm", "skill") != "skill":
        return os.path.join(run_dir, "cells", safe, f"arm-{cell.arm}", f"r{cell.rep}")
    return os.path.join(run_dir, "cells", safe, f"r{cell.rep}")


@dataclass
class ExecutionContext:
    """Workspace preparation for one cell (arm isolation seam).

    skill arm: worktree as-is (frozen skill installed).
    noskill arm: skill dir moved aside for the cell, restored after.
    faq_off arm: client FAQ cache moved aside for the cell, restored after.
    run_study executes cells SERIALLY, so move-aside is safe; cleanup is
    guaranteed by run_cell's finally and verified by the caller.
    """
    cwd: str
    cleanup: Any = None      # callable or None
    provenance: dict = None  # what was hidden/derived

    def close(self):
        if self.cleanup:
            self.cleanup()
            self.cleanup = None


def recover_arm_state(study: Study) -> None:
    """CR-206: a crash between hide and restore leaves *.arm-hidden behind,
    silently contaminating later skill-arm cells (e.g. FAQ dir missing).
    Recover when unambiguous; refuse when both canonical and hidden exist."""
    skill_dir = os.path.join(study.worktree, ".claude", "skills", "prelude")
    candidates = [skill_dir + ".arm-hidden",
                  os.path.join(skill_dir, "pages", study.wiki_key,
                               "prelude-faq") + ".arm-hidden"]
    for hidden in candidates:
        if not os.path.exists(hidden):
            continue
        canonical = hidden[: -len(".arm-hidden")]
        if os.path.exists(canonical):
            raise SystemExit(
                f"BOTH {canonical} and {hidden} exist — ambiguous arm state "
                "from a crashed run; resolve manually before running.")
        os.rename(hidden, canonical)
        print(f"[arm-recover] restored {canonical} from stale {hidden}")


def prepare_cell(study: Study, cell: Cell) -> ExecutionContext:
    arm = getattr(cell, "arm", "skill")
    skill_dir = os.path.join(study.worktree, ".claude", "skills", "prelude")
    if arm == "skill":
        # baseline check: a stale hidden dir means a prior arm crashed mid-cell
        recover_arm_state(study)
        return ExecutionContext(cwd=study.worktree, provenance={"arm": "skill"})
    if arm == "noskill":
        hidden = skill_dir + ".arm-hidden"
        if os.path.exists(hidden):
            raise SystemExit(f"stale arm-hidden dir exists: {hidden} — restore first")
        os.rename(skill_dir, hidden)

        def _restore():
            if os.path.exists(hidden):
                os.rename(hidden, skill_dir)
        return ExecutionContext(cwd=study.worktree, cleanup=_restore,
                                provenance={"arm": "noskill", "hidden": hidden})
    if arm == "faq_off":
        faq = os.path.join(skill_dir, "pages", study.wiki_key, "prelude-faq")
        hidden = faq + ".arm-hidden"
        if os.path.exists(hidden):
            raise SystemExit(f"stale arm-hidden dir exists: {hidden} — restore first")
        os.rename(faq, hidden)

        def _restore():
            if os.path.exists(hidden):
                os.rename(hidden, faq)
        return ExecutionContext(cwd=study.worktree, cleanup=_restore,
                                provenance={"arm": "faq_off", "hidden": hidden})
    raise SystemExit(f"unknown arm {arm!r}")


def cell_done(run_dir: str, cell: Cell) -> bool:
    rec = os.path.join(_cell_dir(run_dir, cell), "record.json")
    if not os.path.exists(rec):
        return False
    try:
        with open(rec) as f:
            return json.load(f).get("status") == "ok"
    except Exception:  # noqa: BLE001
        return False


_CHILD_ENV_ALLOW = ("PATH", "TERM", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL")


_RUN_MODES = ("full", "activation_killed")


def _truncate_to_last_newline(path: str) -> None:
    """Drop any bytes after the final newline so the file is valid JSONL."""
    try:
        with open(path, "rb+") as f:
            data = f.read()
            nl = data.rfind(b"\n")
            if 0 <= nl < len(data) - 1:
                f.seek(nl + 1)
                f.truncate()
    except OSError:
        pass


def _saw_skill_activation(lines) -> bool:
    """True if any complete JSONL line is an assistant turn invoking the native
    Skill tool for 'prelude' — the activation boundary used by the stream-kill
    run mode. It fires BEFORE the skill body runs prelude.sh, so killing here
    still records activation (trace_metrics counts the Skill tool_use)."""
    for raw in lines:
        raw = raw.strip()
        if not raw.startswith(b"{") or b'"Skill"' not in raw:
            continue
        try:
            ev = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        if ev.get("type") != "assistant":
            continue
        for blk in (ev.get("message") or {}).get("content") or []:
            if blk.get("type") == "tool_use" and blk.get("name") == "Skill":
                inp = blk.get("input") or {}
                if (inp.get("skill") or inp.get("name")) == "prelude":
                    return True
    return False


def run_cell(study: Study, run_dir: str, cell: Cell, home_template: str) -> dict:
    cdir = _cell_dir(run_dir, cell)
    os.makedirs(cdir, exist_ok=True)
    jsonl = os.path.join(cdir, "stream.jsonl")

    run_home = tempfile.mkdtemp(prefix="evals-home-")
    shutil.rmtree(run_home)
    shutil.copytree(home_template, run_home)

    auth_name, token, _auth_src = resolve_auth(study)   # token = the secret (used by the redactor)
    env = {k: v for k, v in os.environ.items() if k in _CHILD_ENV_ALLOW}
    env["HOME"] = run_home
    env[auth_name] = token   # inject under the RESOLVED var name, into the child env only (never argv)
    env["PRELUDE_ANALYTICS_ENABLED"] = str(
        study.raw["pollution_guard"]["analytics_enabled"])

    cmd = ["claude", "-p", "--model", study.raw["model"]["id"],
           "--output-format", "stream-json", "--verbose"]
    for flag in study.raw["model"]["cli_flags"]:
        cmd.append(str(flag))
    if cell.capped:
        cmd += ["--max-turns", str(study.raw["runs"]["max_turns_activation"]),
                "--disallowedTools", "Agent", "Task"]
    else:
        # full protocol: uncapped unless max_turns_full is set (null/absent =
        # omit --max-turns); delegation stays disabled so observation stays
        # single-context.
        mtf = study.raw["runs"].get("max_turns_full")
        if mtf:
            cmd += ["--max-turns", str(mtf)]
        cmd += ["--disallowedTools", "Agent", "Task"]

    timeout = int(study.raw["runs"]["timeout_seconds"])
    run_mode = study.run_mode   # derived from the category profile, not raw config
    if run_mode not in _RUN_MODES:
        # CR-002: a typo/bad mapping must not silently run full-cost as "full"
        raise ValueError(f"unknown run_mode {run_mode!r}; expected one of {_RUN_MODES}")
    t0 = time.time()
    status, err, rc = "ok", None, None
    killed_on_activation = False
    # CR-204: stream-kill must never truncate a full-protocol (answer) cell
    killed_eligible = (run_mode == "activation_killed"
                       and getattr(cell, "protocol", "activation") == "activation")
    tok_b = token.encode()
    proc = None
    ectx = prepare_cell(study, cell)   # arm isolation (skill arm = no-op)
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                cwd=ectx.cwd, env=env,
                                start_new_session=True)
        try:
            proc.stdin.write(cell.text.encode())
            proc.stdin.close()
        except BrokenPipeError:
            pass
        deadline = t0 + timeout
        # CR-102: selector-based non-blocking reads so the deadline always fires
        sel = selectors.DefaultSelector()
        os.set_blocking(proc.stdout.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ)
        # CR-101: redact on the FULL buffer, emit only bytes that can no
        # longer be a token prefix (keep len(token)-1 tail until flush).
        hold = max(len(tok_b) - 1, 0)
        buf = b""
        detect_buf = b""   # activation_killed mode: scan complete JSONL lines
        with open(jsonl, "wb") as out:
            def _emit(final: bool = False):
                nonlocal buf
                buf = buf.replace(tok_b, b"[REDACTED_TOKEN]")
                cut = len(buf) if final else max(0, len(buf) - hold)
                out.write(buf[:cut])
                buf = buf[cut:]
            while True:
                if time.time() > deadline:
                    status = "timeout"
                    break
                if not sel.select(timeout=1.0):
                    if proc.poll() is not None:
                        break
                    continue
                chunk = proc.stdout.read(262144)
                if chunk:
                    buf += chunk
                    _emit()
                    if killed_eligible and not killed_on_activation:
                        detect_buf += chunk
                        lines = detect_buf.split(b"\n")
                        detect_buf = lines.pop()   # keep the partial tail line
                        if _saw_skill_activation(lines):
                            killed_on_activation = True
                            break
                elif proc.poll() is not None:
                    break
            _emit(final=True)
        if killed_on_activation:
            # CR-001: the final chunk may carry a partial next record after the
            # complete Skill line; drop any trailing bytes past the last newline
            # so the saved trace stays valid JSONL.
            _truncate_to_last_newline(jsonl)
        rc = proc.returncode
    except Exception as e:  # noqa: BLE001
        status, err = "infra_error", f"{e.__class__.__name__}: {e}"
    finally:
        # CR-009: guaranteed group teardown regardless of leader state
        if proc is not None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            # CR-003: reap after SIGKILL so exit_code reflects the signal
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            if rc is None:
                rc = proc.returncode
        shutil.rmtree(run_home, ignore_errors=True)
        ectx.close()   # restore any arm-hidden dirs (noskill / faq_off)

    metrics = trace_metrics.extract(jsonl, wiki_key=study.wiki_key) \
        if os.path.exists(jsonl) else {}

    # classification (CR-005): failures must never read as non-activation
    if metrics.get("rate_limit", {}).get("status") == "rejected":
        status = "rejected"
    elif status == "ok" and killed_on_activation:
        # we intentionally terminated the process at the Skill activation event,
        # so there is no result event — that is success, not an infra failure.
        # init + resolved model precede activation and must still be present.
        if not metrics.get("skill_invoked"):
            status, err = "infra_error", "killed but no activation signal in trace"
        elif not metrics.get("saw_init"):
            status, err = "infra_error", "no init event in trace"
        elif not metrics.get("model_resolved"):
            status, err = "infra_error", "resolved model missing from trace"
        elif metrics["model_resolved"] != study.raw["model"]["id"]:
            status, err = "infra_error", f"model mismatch: {metrics['model_resolved']}"
    elif status == "ok":
        if not metrics.get("saw_result"):
            status, err = "infra_error", f"no result event in trace (exit {rc})"
        elif not metrics.get("saw_init"):
            status, err = "infra_error", "no init event in trace"
        elif not metrics.get("model_resolved"):
            status, err = "infra_error", "resolved model missing from trace"
        elif metrics.get("result_is_error") and not (
                cell.capped and metrics.get("result_subtype") == "error_max_turns"):
            status, err = "infra_error", f"result error: {metrics.get('result_subtype')}"
        elif metrics.get("model_resolved") \
                and metrics["model_resolved"] != study.raw["model"]["id"]:
            status, err = "infra_error", f"model mismatch: {metrics['model_resolved']}"
        elif rc not in (0, None) and not (
                cell.capped and metrics.get("result_subtype") == "error_max_turns"):
            # CR-208: nonzero CLI exit must never read as a quiet non-activation
            status, err = "infra_error", f"nonzero exit code {rc}"

    record = {
        "cell": asdict(cell),   # includes meta/arm/protocol (schema: arm)
        "arm_provenance": ectx.provenance,
        "status": status,
        "error": err,
        "exit_code": rc,
        "run_mode": run_mode,
        "terminated_on_activation": killed_on_activation,
        "started_at": datetime.fromtimestamp(t0, timezone.utc).isoformat(),
        "duration_seconds": round(time.time() - t0, 1),
        **metrics,
    }
    _atomic_json(os.path.join(cdir, "record.json"), record)
    return record


def make_home_template(run_dir: str) -> str:
    home = os.path.join(run_dir, "home-template")
    if not os.path.isdir(home):
        os.makedirs(os.path.join(home, ".claude"), exist_ok=True)
        with open(os.path.join(home, ".claude.json"), "w") as f:
            json.dump({"hasCompletedOnboarding": True}, f)
        with open(os.path.join(home, ".claude", "settings.json"), "w") as f:
            f.write("{}\n")
    return home


def run_study(study: Study, run_dir: str, progress_cb=print) -> dict:
    cells = build_plan(study)
    os.makedirs(run_dir, exist_ok=True)
    recover_arm_state(study)   # CR-206: heal stale arm-hidden before verifying
    # Skill: explicit --skill-zip/local.yaml, else reuse the resumed run's cached sha,
    # else download once. Then install (collision-safe) and byte-verify.
    _resume_sha = None
    _mp0 = os.path.join(run_dir, "manifest.json")
    if os.path.exists(_mp0):
        try:
            _resume_sha = json.load(open(_mp0)).get("skill_zip_sha256")
        except Exception:  # noqa: BLE001
            pass
    _zip = resolve_skill_zip(study, resume_sha=_resume_sha)
    study.local.setdefault("target", {})["skill_zip"] = _zip   # effective zip: verify + fingerprint use it
    install_skill(study, _zip)
    skill_prov = verify_installed_skill(study)

    # Source alignment (fail-closed) + non-secret auth provenance, for the manifest.
    _auth_var, _sec, _auth_src = resolve_auth(study)
    _sec = None  # drop the secret immediately; only var + source go to the manifest
    _drift_ok = bool(study.raw.get("runs", {}).get("allow_source_drift"))
    _alignment = check_source_alignment(study, _drift_ok)
    _auth = {"var": _auth_var, "source": _auth_src}

    manifest_path = os.path.join(run_dir, "manifest.json")
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path) as f:
                manifest = json.load(f)
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"corrupt manifest in {run_dir}: {e} — use a new run id")
        if manifest.get("study_fingerprint") != study_fingerprint(study):
            raise SystemExit(
                "resume refused: study fingerprint changed (config/banks/model/"
                "skill/target differ from the original run). Start a new run.")
        try:
            with open(os.path.join(run_dir, "plan.json")) as f:
                stored = json.load(f)
        except Exception as e:  # noqa: BLE001
            raise SystemExit(f"resume refused: stored plan unreadable ({e})")
        def _norm(c: dict) -> tuple:
            return (c["qid"], c["rep"], c.get("arm", "skill"), c["text"],
                    c.get("capped"), c.get("protocol", "activation"),
                    c.get("expect_activation"), c.get("stratum"))
        rebuilt = [_norm(d) for d in plan_dicts(cells)]
        kept = [_norm(d) for d in stored]
        if rebuilt != kept:
            # CR-205: execution semantics (text/capped/protocol/…) must match,
            # not just identity — else remaining cells run under different
            # semantics than the completed records.
            raise SystemExit("resume refused: stored plan differs from rebuilt plan")
        # CR: a resume can happen under a NOW-dirty harness or drifted/dirty source.
        # Provenance only ever DOWNGRADES: if current provenance is worse than what the
        # stored manifest recorded, permanently mark the run non-publishable (never re-upgrade).
        _now_reasons: list[str] = []
        if bool(_git(["status", "--porcelain"], REPO_ROOT)):
            _now_reasons.append("harness tree dirty at resume")
        if not _alignment.get("source_aligned", False):
            _now_reasons.append("worktree not aligned to the wiki commit at resume")
        if _now_reasons and manifest.get("publishable", True):
            manifest["publishable"] = False
            manifest["publishable_reasons"] = list(manifest.get("publishable_reasons", [])) + _now_reasons
            manifest["source_alignment_at_resume"] = _alignment
            _atomic_json(manifest_path, manifest)
            progress_cb(f"resume: provenance downgraded to non-publishable ({'; '.join(_now_reasons)})")
    else:
        manifest = write_manifest(study, run_dir, cells, skill_prov,
                                  alignment=_alignment, auth=_auth)

    home_template = make_home_template(run_dir)
    margin = int(study.raw["runs"]["rate_limit_margin_seconds"])
    total = len(cells)
    done = sum(1 for c in cells if cell_done(run_dir, c))
    progress_cb(f"plan: {total} cells; already complete: {done}")

    consecutive_walls = 0
    for cell in cells:
        if cell_done(run_dir, cell):
            continue
        attempts = 0
        while True:
            attempts += 1
            rec = run_cell(study, run_dir, cell, home_template)
            if rec["status"] == "rejected":
                consecutive_walls += 1
                reset = rec.get("rate_limit", {}).get("resets_at") or 0
                wait = max(60, int(reset) - int(time.time()) + margin)
                if attempts > 3 or consecutive_walls > 6:
                    _atomic_json(os.path.join(run_dir, "paused.json"),
                                 {"at": _now(), "next_reset": reset,
                                  "cell": cell.qid, "rep": cell.rep})
                    raise StudyPaused(
                        f"persistent rate-limit wall (next reset ~{reset}); "
                        f"study paused after {done}/{total} — resume with the "
                        f"same run id later")
                progress_cb(f"{cell.qid} r{cell.rep}: rate-limited, sleeping {wait}s")
                time.sleep(wait)
                continue
            consecutive_walls = 0
            break
        done += 1
        progress_cb(f"[{done}/{total}] {cell.qid} r{cell.rep} "
                    f"{rec['status']} {rec.get('duration_seconds')}s "
                    f"act={rec.get('skill_invoked')} "
                    f"wiki={len(rec.get('wiki_pages_read') or [])}")

    end_rev = _wiki_revision(study)
    start_rev = str(manifest.get("wiki_revision_at_start"))
    manifest["wiki_revision_at_end"] = end_rev
    manifest["bracket_valid"] = (
        end_rev == start_rev
        and not str(end_rev).startswith("unreachable")
        and not start_rev.startswith("unreachable"))
    all_ok = all(cell_done(run_dir, c) for c in cells)
    manifest["status"] = "complete" if all_ok else "incomplete"
    if all_ok:
        manifest["completed_at"] = _now()
    _atomic_json(manifest_path, manifest)
    if os.path.exists(os.path.join(run_dir, "paused.json")):
        os.unlink(os.path.join(run_dir, "paused.json"))
    return manifest

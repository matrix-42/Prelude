#!/usr/bin/env python3
"""exp/3 audit driver: judge sampled claims against pinned-source evidence.

One judgment file per (unit, arm, repeat), carrying prompt/evidence/model
hashes so a resume rejects stale outputs. Inherits judge_run.py's wall
discipline: retry with backoff, abort on consecutive failures, worker pool.

Usage:
  python3 evals/scripts/audit_run.py --sample evals/local/exp3/sample_stage2.json \
      --worktree <source worktree pinned at the wiki's generation commit> \
      --out evals/local/exp3/judgments [--repeats 3] [--workers 6] \
      [--strata reverse_refs] [--model claude-opus-4-8]
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")))

from prelude_bench import claim_audit as ca  # noqa: E402


def _sha(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()[:16]


def _extract_json(text: str):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def judge_once(prompt: str, model: str, timeout: int = 300):
    """One judge call. Any failure — nonzero exit, timeout, unlaunchable
    binary — is a failed attempt (None, None), so the retry loop and the
    consecutive-failure wall see every failure mode alike."""
    cmd = ["claude", "-p", "--model", model, "--output-format", "json",
           "--tools", ""]
    try:
        r = subprocess.run(cmd, input=prompt, capture_output=True,
                           text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None, None
    if r.returncode != 0:
        return None, None
    try:
        env = json.loads(r.stdout)
        usage = env.get("usage") or {}
        return _extract_json(env.get("result") or ""), usage
    except json.JSONDecodeError:
        return _extract_json(r.stdout), None


REQUIRED = ("context", "coverage", "type_shape", "functionality")


def valid_verdicts(v, identifier_anchored: bool) -> bool:
    """The five-binary contract: the four checks are real booleans; the
    name check is a boolean for identifier-anchored units. For an
    identifier-free unit the name check is n/a and is stored as None
    whatever the judge returned."""
    if not isinstance(v, dict):
        return False
    if not all(isinstance(v.get(k), bool) for k in REQUIRED):
        return False
    return (not identifier_anchored) or isinstance(v.get("name"), bool)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", required=True)
    ap.add_argument("--worktree", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--arm", default="0hop")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--strata", default="", help="comma list; empty = all")
    ap.add_argument("--model", default="claude-opus-4-8")
    a = ap.parse_args()

    sample = json.load(open(a.sample))
    strata = {s for s in a.strata.split(",") if s}
    units = [u for u in sample["units"]
             if not strata or u["stratum"] in strata]
    os.makedirs(a.out, exist_ok=True)

    graph = None
    if a.arm != "0hop":
        graph = ca.build_import_graph(a.worktree)

    work = []
    skipped = 0
    for u in units:
        bundle = (ca.build_bundle(u, a.worktree) if a.arm == "0hop"
                  else ca.build_arm_bundle(u, a.worktree, a.arm, graph))
        if not bundle["pieces"]:
            skipped += 1
            continue
        evidence = "\n\n".join(
            f"--- {p['path']} lines {p['span'][0]}-{p['span'][1]}"
            f"{' (file head only)' if p.get('headless') else ''} ---\n"
            f"{p['text']}" for p in bundle["pieces"])
        if a.arm != "0hop" and not bundle.get("neighbour_files"):
            skipped += 1      # arms identical to 0hop contribute no flips
            continue
        name_na = ("" if u["identifier_anchored"] else
                   ' The claim names no identifier — return "name": null.')
        prompt = ca.AUDIT_PROMPT.format(page=u["page"], claim=u["text"],
                                        evidence=evidence, name_na=name_na)
        ph, eh = _sha(prompt), _sha(evidence)
        for rep in range(a.repeats):
            fn = f"{u['uid'].replace('/', '_').replace('#', '_')}.{a.arm}.r{rep}.json"
            path = os.path.join(a.out, fn)
            if os.path.exists(path):
                try:
                    j = json.load(open(path))
                    if (j["provenance"]["prompt_sha"] == ph
                            and j["provenance"]["model"] == a.model):
                        continue      # valid resume
                except Exception:  # noqa: BLE001
                    pass
                os.unlink(path)       # stale provenance: re-judge
            work.append((u, bundle, prompt, ph, eh, rep, path))

    print(f"{len(units)} units, {skipped} skipped (empty bundle), "
          f"{len(work)} judge calls to run (arm={a.arm}, "
          f"repeats={a.repeats}, model={a.model})")

    lock = threading.Lock()
    state = {"done": 0, "failed": 0, "consecutive": 0, "abort": False,
             "gate_tokens": 0}

    def one(item):
        u, bundle, prompt, ph, eh, rep, path = item
        if state["abort"]:
            return
        verdicts = usage = None
        for attempt in range(3):
            if state["abort"]:
                return
            verdicts, usage = judge_once(prompt, a.model)
            if valid_verdicts(verdicts, u["identifier_anchored"]):
                break
            verdicts = None
            time.sleep(5 * (attempt + 1))
        with lock:
            if verdicts is None:
                state["failed"] += 1
                state["consecutive"] += 1
                if state["consecutive"] >= 8:
                    state["abort"] = True
                    print("  ABORT: 8 consecutive failures (wall). Re-run "
                          "to resume.", flush=True)
                return
            state["done"] += 1
            state["consecutive"] = 0
            u_ = usage or {}
            state["gate_tokens"] += ((u_.get("input_tokens") or 0)
                                     + (u_.get("cache_creation_input_tokens") or 0)
                                     + (u_.get("output_tokens") or 0))
        out = {"unit": {k: u[k] for k in
                        ("uid", "page", "stratum", "identifier_anchored",
                         "text")},
               "arm": a.arm, "repeat": rep,
               "binaries": dict(
                   {k: verdicts[k] for k in REQUIRED},
                   name=(verdicts.get("name") if u["identifier_anchored"]
                         else None)),
               "bundle": {"lines": bundle["lines"],
                          "truncated": bundle["truncated"],
                          "dropped_citations": bundle["dropped_citations"]},
               "usage": usage,
               "provenance": {"prompt_sha": ph, "evidence_sha": eh,
                              "model": a.model,
                              "prompt_version": "audit-v1"}}
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(out, f, indent=1)
        os.replace(tmp, path)
        with lock:
            n = state["done"] + state["failed"]
            if n % 20 == 0:
                print(f"  {n}/{len(work)} (failed {state['failed']}, "
                      f"gate {state['gate_tokens']:,})", flush=True)

    if a.workers > 1:
        with cf.ThreadPoolExecutor(max_workers=a.workers) as ex:
            list(ex.map(one, work))
    else:
        for w in work:
            one(w)
    print(f"done={state['done']} failed={state['failed']} "
          f"gate_tokens={state['gate_tokens']:,}")
    return 2 if state["abort"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

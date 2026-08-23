#!/usr/bin/env python3
"""Merge two single-arm run dirs into one A/B run dir for ab_contrast_report.

The harness binds ONE wiki per run (the skill zip), so a wiki-variant A/B is
executed as two runs over the same bank. This tool relabels each run's
records with the given arm name and writes a merged run dir whose plan.json
carries both arms, so coverage reconciliation stays honest.

Usage:
  merge_ab_runs.py --run-a <dir> --arm-a armA --run-b <dir> --arm-b armB \
                   --out <merged-dir> [--source-arm skill]

Only cells whose original arm == --source-arm (default "skill") are taken
from each input run — the noskill anchor, if present, is copied from run A
verbatim under its own arm name.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys


def _load_cells(run_dir: str):
    import glob
    for p in glob.glob(os.path.join(run_dir, "cells", "**", "record.json"),
                       recursive=True):
        try:
            with open(p) as f:
                yield p, json.load(f)
        except Exception:  # noqa: BLE001
            continue


def _write_record(out_dir: str, rec: dict) -> None:
    c = rec["cell"]
    d = os.path.join(out_dir, "cells", str(c["qid"]),
                     f"arm-{c['arm']}", f"r{c['rep']}")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "record.json"), "w") as f:
        json.dump(rec, f)


def merge(run_a: str, arm_a: str, run_b: str, arm_b: str, out: str,
          source_arm: str = "skill") -> dict:
    if arm_a == arm_b:
        raise SystemExit("arm names must differ")
    if os.path.exists(out) and os.listdir(out):
        raise SystemExit(f"refusing to write into non-empty {out}")
    os.makedirs(out, exist_ok=True)
    plan: list[dict] = []
    counts = {arm_a: 0, arm_b: 0, "noskill": 0}
    for src, arm in ((run_a, arm_a), (run_b, arm_b)):
        for _, rec in _load_cells(src):
            orig = rec["cell"].get("arm", "skill")
            if orig == source_arm:
                rec["cell"]["arm"] = arm
                rec["cell"]["merged_from"] = os.path.basename(src.rstrip("/"))
                _write_record(out, rec)
                plan.append({"qid": rec["cell"]["qid"],
                             "rep": rec["cell"].get("rep", 0), "arm": arm})
                counts[arm] += 1
            elif orig == "noskill" and src == run_a:
                _write_record(out, rec)
                plan.append({"qid": rec["cell"]["qid"],
                             "rep": rec["cell"].get("rep", 0),
                             "arm": "noskill"})
                counts["noskill"] += 1
    # The merged plan reflects what was MERGED, not the source plans — the
    # per-run publishability gates already validated source coverage; note
    # both source dirs for provenance.
    with open(os.path.join(out, "plan.json"), "w") as f:
        json.dump(plan, f, indent=1)
    with open(os.path.join(out, "merge-manifest.json"), "w") as f:
        json.dump({"run_a": run_a, "arm_a": arm_a,
                   "run_b": run_b, "arm_b": arm_b,
                   "source_arm": source_arm, "counts": counts}, f, indent=1)
    return counts


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-a", required=True)
    ap.add_argument("--arm-a", default="armA")
    ap.add_argument("--run-b", required=True)
    ap.add_argument("--arm-b", default="armB")
    ap.add_argument("--out", required=True)
    ap.add_argument("--source-arm", default="skill")
    a = ap.parse_args()
    counts = merge(a.run_a, a.arm_a, a.run_b, a.arm_b, a.out, a.source_arm)
    print(json.dumps(counts))


if __name__ == "__main__":
    main()

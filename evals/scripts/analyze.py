#!/usr/bin/env python3
"""Analyze a run directory into summary.json + REPORT.md (works on partials)."""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.analysis import analyze_run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dir")
    args = ap.parse_args()
    run_dir = args.run_dir.rstrip("/")

    report, md = analyze_run(run_dir)
    out_dir = os.path.join(run_dir, "analysis")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(report, f, indent=1)
    with open(os.path.join(out_dir, "REPORT.md"), "w") as f:
        f.write(md)
    print(md)
    print(f"written: {out_dir}/summary.json, {out_dir}/REPORT.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""FAQ-disjointness gate (mechanical retrieval half; recall-oriented).

For each candidate question, score every FAQ page by TECHNICAL-ANCHOR hits
(not natural-language tokens — zh/en questions share anchors, not words):
  - anchors declared on the candidate (`anchors:` list — module names, class
    or file names, endpoint paths, domain terms in English)
  - matched against FAQ title + body + cited files (case-insensitive).
Output: top hits per candidate with matched anchors, so a human (plus codex)
can adjudicate the content-level half (does any FAQ — or union — supply the
candidate's MUST facts?). Deliberately over-flags: a hit is a REVIEW cue,
not an automatic rejection.

Usage: python3 evals/scripts/faq_gate.py <candidates.yaml> <faq-inventory.json>
Candidates yaml: {questions: [{id, text, anchors: [..], must_facts: [..]}]}
"""
from __future__ import annotations

import json
import os
import re
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from prelude_bench.config import load_yaml  # noqa: E402


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower())


def gate(cands_path: str, inv_path: str) -> int:
    cands = load_yaml(cands_path)["questions"]
    inv = json.load(open(inv_path))
    faqs = [(p["slug"], p["title"], _norm(p["title"] + " " + p["body"]) +
             " " + " ".join(_norm(c) for c in p.get("cited_files", [])))
            for p in inv["pages"]]
    worst = 0
    for q in cands:
        anchors = [a.lower() for a in q.get("anchors", [])]
        if not anchors:
            print(f"[{q['id']}] NO ANCHORS DECLARED — cannot gate; add anchors")
            worst = max(worst, 2)
            continue
        scored = []
        for slug, title, blob in faqs:
            hits = [a for a in anchors if _norm(a) in blob]
            if hits:
                scored.append((len(hits) / len(anchors), hits, slug, title))
        scored.sort(reverse=True)
        top = scored[0] if scored else (0.0, [], "-", "(no FAQ shares any anchor)")
        flag = ("REVIEW" if top[0] >= 0.5 else
                "ok-scrutinize" if top[0] >= 0.34 else "ok-disjoint")
        if flag == "REVIEW":
            worst = max(worst, 1)
        print(f"[{q['id']}] {flag}  top={top[0]:.2f} "
              f"hits={top[1]} vs {top[2][:48]}")
        for frac, hits, slug, title in scored[1:3]:
            print(f"          next={frac:.2f} hits={hits} vs {slug[:48]}")
    return worst


if __name__ == "__main__":
    raise SystemExit(gate(sys.argv[1], sys.argv[2]))

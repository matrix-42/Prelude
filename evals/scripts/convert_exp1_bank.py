#!/usr/bin/env python3
"""Convert the exp/1 draft bank (prod-FAQ distillation) into the harness
bank schema (kind: questions) plus per-question answer-key files.

- questions: id/text/stratum; also_asked variants are folded into the key
  file header (context for judges, never sent to the agent).
- negatives: stratum=negative, expect_activation left true (they are
  NATURAL questions whose gold lies outside the generated scope — the
  agent SHOULD consult and then answer from source/decline; they are
  excluded from the quality screen by stratum, not by activation).
- keys/qNN.md: gold facts + gold sources from the draft — the dual-judge
  overlay's reference material.

Usage: convert_exp1_bank.py <draft.yaml> <out-bank.yaml>
"""
from __future__ import annotations

import os
import sys

import yaml


def main() -> None:
    draft_path, out_path = sys.argv[1], sys.argv[2]
    with open(draft_path, encoding="utf-8") as f:
        draft = yaml.safe_load(f)
    out_dir = os.path.dirname(os.path.abspath(out_path))
    keys_dir = os.path.join(out_dir, "keys-exp1")
    os.makedirs(keys_dir, exist_ok=True)

    questions = []
    for q in draft.get("questions", []):
        qid = q["id"]
        key_rel = f"keys-exp1/{qid}.md"
        with open(os.path.join(out_dir, key_rel), "w", encoding="utf-8") as f:
            f.write(f"# Answer key — {qid}\n\n")
            f.write(f"Question: {q['question']}\n\n")
            if q.get("also_asked"):
                f.write("Also asked:\n")
                for v in q["also_asked"]:
                    f.write(f"- {v}\n")
                f.write("\n")
            f.write("## Gold facts (verified at the frozen commit)\n")
            for fact in q.get("gold_facts", []):
                f.write(f"- {fact}\n")
            f.write("\n## Gold sources\n")
            for src in q.get("gold_sources", []):
                f.write(f"- {src}\n")
            if q.get("verified_at_frozen"):
                f.write(f"\n(verified_at_frozen: {q['verified_at_frozen']})\n")
        questions.append({
            "id": qid,
            "stratum": "lookup",
            "text": q["question"],
            "key": key_rel,
            "expect_activation": True,
        })
    for n in draft.get("negatives", []):
        questions.append({
            "id": n["id"],
            "stratum": "negative",
            "text": n["question"],
            "expect_activation": True,
        })

    bank = {"bank": {"name": "exp1-fortincm-prod-v1", "kind": "questions",
                     "frozen": False},
            "questions": questions}
    with open(out_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(bank, f, sort_keys=False, allow_unicode=True)
    print(f"wrote {out_path}: {len(questions)} questions "
          f"({sum(1 for q in questions if q['stratum'] == 'negative')} negatives), "
          f"keys in {keys_dir}")


if __name__ == "__main__":
    main()

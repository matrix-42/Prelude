"""Dual-judge execution for ANSWER_OK (fills the frozen judgment.schema seam).

PREREGISTERED (frozen before any exp/1 result was seen, 2026-08-11):
    answer_ok := must_recall >= 0.5  AND  hallucinations == 0
must_recall = covered MUST-facts / total MUST-facts from the answer key;
a fact judged CONTRADICTED both fails coverage and counts as a
hallucination. Judges see a BLINDED label (arm hidden). Two judges (claude and an
independent secondary CLI) run independently; disagreement on answer_ok is left for
source-arbitrated reconciliation (schema `reconciliation`), never averaged.

ReFEree-informed choices (paper-notes/14-referee.md): per-fact BINARY
verdicts instead of graded scores; score-only JSON output; judging is
repeatable per seed label (run-to-run flip rate ~10% in the paper — callers
should run >=3 passes before trusting a single number).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from typing import Any, Optional

JUDGE_PROMPT_TEMPLATE = """You are grading ONE answer against a fixed answer key. Output ONLY a JSON object, no prose.

## Question
{question}

## Answer under test (label: {blind_label})
{answer}

## Answer key — MUST facts (each verified against source at the frozen commit)
{must_facts}

For EACH must-fact, decide independently:
- "covered": the answer states this fact (any wording; partial coverage of a multi-part fact counts only if the load-bearing part is present)
- "absent": the answer does not state it
- "contradicted": the answer asserts the OPPOSITE or an incompatible version

Then list answer claims that CONTRADICT the key or invent specifics not in the key AND not plausibly from the same sources (hallucinations). Judge ONLY against the key — do not use outside knowledge of the codebase.

JSON shape:
{{"facts": [{{"idx": 0, "verdict": "covered|absent|contradicted"}}, ...],
  "hallucinations": [{{"claim": "...", "reason": "..."}}, ...]}}"""


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def blind_label(qid: str, rep: int, arm: str, salt: str = "exp1") -> str:
    return "ans-" + _sha(f"{salt}:{qid}:{rep}:{arm}")[:8]


def parse_key_file(path: str) -> dict[str, Any]:
    """Answer-key files carry '## Gold facts' bullets (MUST facts) and
    '## Gold sources' bullets."""
    facts: list[str] = []
    sources: list[str] = []
    section = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip()
            if line.startswith("## Gold facts"):
                section = "facts"
            elif line.startswith("## Gold sources"):
                section = "sources"
            elif line.startswith("#"):
                section = None
            elif line.startswith("- ") and section == "facts":
                facts.append(line[2:].strip())
            elif line.startswith("- ") and section == "sources":
                sources.append(line[2:].strip())
    return {"facts": facts, "sources": sources}


def build_judge_prompt(question: str, answer: str, must_facts: list[str],
                       label: str) -> str:
    facts_block = "\n".join(f"{i}. {f}" for i, f in enumerate(must_facts))
    return JUDGE_PROMPT_TEMPLATE.format(
        question=question, answer=answer or "(empty answer)",
        must_facts=facts_block, blind_label=label)


def score_from_verdicts(verdicts: dict[str, Any], n_facts: int) -> dict[str, Any]:
    """PREREGISTERED scoring: answer_ok = must_recall>=0.5 and 0 hallucinations.
    A contradicted fact is BOTH uncovered and a hallucination."""
    facts = verdicts.get("facts") or []
    by_idx = {f.get("idx"): (f.get("verdict") or "").lower() for f in facts}
    covered = sum(1 for i in range(n_facts) if by_idx.get(i) == "covered")
    contradicted = sum(1 for i in range(n_facts)
                       if by_idx.get(i) == "contradicted")
    halls = contradicted + len(verdicts.get("hallucinations") or [])
    must_recall = covered / n_facts if n_facts else 0.0
    return {"must_recall": round(must_recall, 4),
            "hallucinations": halls,
            "answer_ok": must_recall >= 0.5 and halls == 0}


def _extract_json(text: str) -> Optional[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return None


def run_judge_llm(prompt: str, judge: str, timeout: int = 300) -> Optional[dict]:
    """One judge call. `claude`: the product's own provider CLI, no tools.
    `secondary`: an independent second-opinion CLI resolved from the
    PRELUDE_EVALS_SECONDARY_JUDGE_CMD environment variable (set in the
    machine-local env, never committed) — the prompt is passed on stdin.
    Returns the parsed verdict JSON or None (caller records the failure —
    a failed judgment is never a silent answer_ok)."""
    if judge == "claude":
        cmd = ["claude", "-p", "--output-format", "json", "--tools", ""]
        r = subprocess.run(cmd, input=prompt, capture_output=True,
                           text=True, timeout=timeout)
        if r.returncode != 0:
            return None
        try:
            env = json.loads(r.stdout)
            return _extract_json(env.get("result") or "")
        except json.JSONDecodeError:
            return _extract_json(r.stdout)
    if judge == "secondary":
        import shlex as _shlex
        spec = os.environ.get("PRELUDE_EVALS_SECONDARY_JUDGE_CMD")
        if not spec:
            return None
        r = subprocess.run(_shlex.split(spec), input=prompt,
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return None
        return _extract_json(r.stdout)
    raise ValueError(f"unknown judge {judge!r}")


def judge_record(rec: dict, question: str, key_path: str, judge: str,
                 out_dir: str, prompt_version: str = "jv1",
                 llm=run_judge_llm) -> Optional[str]:
    """Judge one record; write judgments/<qid>_r<rep>_<arm>.<judge>.json
    per the frozen schema. Returns the output path (None on judge failure)."""
    cell = rec["cell"]
    key = parse_key_file(key_path)
    if not key["facts"]:
        return None
    label = blind_label(cell["qid"], cell.get("rep", 0), cell.get("arm", ""))
    prompt = build_judge_prompt(question, rec.get("answer_text") or "",
                                key["facts"], label)
    verdicts = llm(prompt, judge)
    if verdicts is None:
        return None
    scores = score_from_verdicts(verdicts, len(key["facts"]))
    out = {
        "join": {"qid": cell["qid"], "rep": cell.get("rep", 0),
                 "arm": cell.get("arm", "")},
        "provenance": {
            "answer_sha256": _sha(rec.get("answer_text") or ""),
            "key_sha256": _sha(json.dumps(key, sort_keys=True)),
            "prompt_sha256": _sha(JUDGE_PROMPT_TEMPLATE + prompt_version),
            "judge": judge, "blind_label": label,
            "judged_at": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(),
        },
        "scores": {
            "claims": [
                {"claim": key["facts"][f.get("idx")] if isinstance(f.get("idx"), int)
                          and 0 <= f["idx"] < len(key["facts"]) else str(f.get("idx")),
                 "verdict": {"covered": "supported"}.get(
                     (f.get("verdict") or "").lower(),
                     (f.get("verdict") or "").lower() or "unverifiable"),
                 "evidence": ""}
                for f in (verdicts.get("facts") or [])
            ],
            "must_recall": scores["must_recall"],
            "nice_recall": None,
            "hallucinations": scores["hallucinations"],
            "answer_ok": scores["answer_ok"],
        },
    }
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(
        out_dir,
        f"{cell['qid'].replace('/', '_')}_r{cell.get('rep', 0)}"
        f"_{cell.get('arm', '')}.{judge}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    return path


def load_judgments(run_dir: str) -> dict[tuple, dict[str, dict]]:
    """(qid, rep, arm) -> {judge: judgment}."""
    import glob
    out: dict[tuple, dict[str, dict]] = {}
    for p in glob.glob(os.path.join(run_dir, "judgments", "*.json")):
        try:
            with open(p) as f:
                j = json.load(f)
        except Exception:  # noqa: BLE001
            continue
        k = (j["join"]["qid"], j["join"]["rep"], j["join"]["arm"])
        out.setdefault(k, {})[j["provenance"]["judge"]] = j
    return out


def answer_ok_value(judgments: dict[str, dict]) -> Optional[float]:
    """Consensus ANSWER_OK for one cell: both judges agree → 0/1; one judge
    only → its verdict (flagged upstream); disagreement → None (needs
    source-arbitrated reconciliation — never averaged)."""
    vals = [j["scores"]["answer_ok"] for j in judgments.values()
            if j.get("scores", {}).get("answer_ok") is not None]
    if not vals:
        return None
    if len(set(vals)) == 1:
        return 1.0 if vals[0] else 0.0
    recon = next((j.get("reconciliation") for j in judgments.values()
                  if j.get("reconciliation")), None)
    if recon and recon.get("final_answer_ok") is not None:
        return 1.0 if recon["final_answer_ok"] else 0.0
    return None

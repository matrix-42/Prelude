"""Dual-judge execution layer (judging.py) + the ANSWER_OK quality contrast.

Pins the PREREGISTERED scoring rule (answer_ok = must_recall >= 0.5 and
0 hallucinations; a contradicted fact fails coverage AND counts as a
hallucination), the blinding, the schema-shaped artifact, the consensus
rule (disagreement -> undecided, never averaged), and the pp-unit paired
contrast. LLM calls are stubbed throughout.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_EVALS = os.path.join(os.path.dirname(__file__), "..", "..", "evals")
sys.path.insert(0, os.path.abspath(_EVALS))

from prelude_bench import judging  # noqa: E402
from prelude_bench.analysis import quality_contrast_report  # noqa: E402

pytestmark = pytest.mark.unit

KEY_MD = """# Answer key — q01

Question: How does X work?

## Gold facts (verified at the frozen commit)
- Fact zero about X
- Fact one about Y
- Fact two about Z

## Gold sources
- src/main/X.java
"""


@pytest.fixture()
def key_path(tmp_path):
    p = tmp_path / "q01.md"
    p.write_text(KEY_MD, encoding="utf-8")
    return str(p)


class TestKeyAndScoring:
    def test_parse_key_file(self, key_path):
        k = judging.parse_key_file(key_path)
        assert len(k["facts"]) == 3 and k["sources"] == ["src/main/X.java"]

    def test_preregistered_threshold(self):
        # 2/3 covered, no hallucinations -> ok
        v = {"facts": [{"idx": 0, "verdict": "covered"},
                       {"idx": 1, "verdict": "covered"},
                       {"idx": 2, "verdict": "absent"}]}
        s = judging.score_from_verdicts(v, 3)
        assert s["answer_ok"] is True and abs(s["must_recall"] - 2 / 3) < 1e-3
        # 1/3 covered -> below 0.5 -> not ok
        v2 = {"facts": [{"idx": 0, "verdict": "covered"}]}
        assert judging.score_from_verdicts(v2, 3)["answer_ok"] is False

    def test_contradiction_is_double_counted(self):
        v = {"facts": [{"idx": 0, "verdict": "covered"},
                       {"idx": 1, "verdict": "covered"},
                       {"idx": 2, "verdict": "contradicted"}]}
        s = judging.score_from_verdicts(v, 3)
        assert s["hallucinations"] == 1 and s["answer_ok"] is False

    def test_blind_label_stable_and_arm_opaque(self):
        a = judging.blind_label("q01", 0, "armA")
        assert a == judging.blind_label("q01", 0, "armA")
        assert a != judging.blind_label("q01", 0, "armB")
        assert "armA" not in a


class TestJudgeRecord:
    def test_writes_schema_shaped_artifact(self, tmp_path, key_path):
        rec = {"cell": {"qid": "q01", "rep": 0, "arm": "armA"},
               "answer_text": "X covers fact zero."}
        stub = lambda prompt, judge: {"facts": [
            {"idx": 0, "verdict": "covered"},
            {"idx": 1, "verdict": "absent"},
            {"idx": 2, "verdict": "absent"}], "hallucinations": []}
        out = judging.judge_record(rec, "How does X work?", key_path,
                                   "claude", str(tmp_path / "judgments"),
                                   llm=stub)
        j = json.load(open(out))
        assert j["join"] == {"qid": "q01", "rep": 0, "arm": "armA"}
        assert j["scores"]["answer_ok"] is False  # 1/3 < 0.5
        assert j["provenance"]["judge"] == "claude"
        assert j["scores"]["claims"][0]["verdict"] == "supported"

    def test_judge_failure_returns_none(self, tmp_path, key_path):
        rec = {"cell": {"qid": "q01", "rep": 0, "arm": "armA"},
               "answer_text": "hi"}
        assert judging.judge_record(rec, "?", key_path, "claude",
                                    str(tmp_path), llm=lambda p, j: None) is None


def _emit(run_dir, qid, rep, arm, judge, ok):
    d = os.path.join(run_dir, "judgments")
    os.makedirs(d, exist_ok=True)
    j = {"join": {"qid": qid, "rep": rep, "arm": arm},
         "provenance": {"judge": judge, "blind_label": "x",
                        "answer_sha256": "", "key_sha256": "",
                        "prompt_sha256": "", "judged_at": ""},
         "scores": {"claims": [], "must_recall": 1.0, "nice_recall": None,
                    "hallucinations": 0 if ok else 3, "answer_ok": ok}}
    with open(os.path.join(d, f"{qid}_r{rep}_{arm}.{judge}.json"), "w") as f:
        json.dump(j, f)


class TestQualityContrast:
    def test_consensus_pairs_and_pp_delta(self, tmp_path):
        rd = str(tmp_path)
        for i in range(4):
            q = f"q{i}"
            for judge in ("claude", "secondary"):
                _emit(rd, q, 0, "armA", judge, ok=True)
                _emit(rd, q, 0, "armB", judge, ok=(i < 2))  # B fails 2 of 4
        rep = quality_contrast_report(rd, "armA", "armB")
        assert rep["n_pairs"] == 4
        assert rep["answer_ok_rate"] == {"armA": 100.0, "armB": 50.0}
        assert rep["delta_pp_ci"]["mean"] == -50.0

    def test_disagreement_is_undecided_not_averaged(self, tmp_path):
        rd = str(tmp_path)
        _emit(rd, "q0", 0, "armA", "claude", ok=True)
        _emit(rd, "q0", 0, "armA", "secondary", ok=False)
        _emit(rd, "q0", 0, "armB", "claude", ok=True)
        _emit(rd, "q0", 0, "armB", "secondary", ok=True)
        rep = quality_contrast_report(rd, "armA", "armB")
        assert rep["n_pairs"] == 0
        assert ["q0", 0, "armA"] in rep["undecided_cells"]

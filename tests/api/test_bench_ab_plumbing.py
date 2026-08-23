"""P0-7 trace-event semantics + the generic A/B paired contrast.

Source-level retrieval metrics need RESOLVED PATHS, not tool names: Read
events carry `path`, parseable shell reads carry `paths`, Grep/Glob events
carry `query` + correlated `matches`, and an unparseable shell read flags
the whole cell `source_attribution: partial` (excluded from source-level
metrics only). The A/B contrast pairs cells by (qid, rep) and quantifies
uncertainty with a question-cluster bootstrap.
"""
from __future__ import annotations

import json
import os
import sys

import pytest

_EVALS = os.path.join(os.path.dirname(__file__), "..", "..", "evals")
sys.path.insert(0, os.path.abspath(_EVALS))

from prelude_bench import trace_metrics  # noqa: E402
from prelude_bench.analysis import ab_contrast_report, cluster_bootstrap_ci  # noqa: E402

pytestmark = pytest.mark.unit


def _trace(tmp_path, blocks, results=()):
    """Build a minimal claude-session JSONL: one assistant message with the
    given tool_use blocks, one user message with tool_results, one result."""
    lines = [
        {"type": "system", "subtype": "init", "model": "sonnet"},
        {"type": "assistant",
         "message": {"id": "m1", "usage": {"output_tokens": 10},
                     "content": blocks}},
    ]
    if results:
        lines.append({"type": "user", "message": {"content": list(results)}})
    lines.append({"type": "result", "subtype": "success", "result": "ans",
                  "usage": {"output_tokens": 10}})
    p = tmp_path / "trace.jsonl"
    p.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    return str(p)


class TestSourceEventSemantics:
    def test_read_event_carries_resolved_path(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Read",
             "input": {"file_path": "/repo/src/Foo.java"}}])
        r = trace_metrics.extract(t)
        ev = [e for e in r["events"] if e["kind"] == "source_read"][0]
        assert ev["path"] == "/repo/src/Foo.java"
        assert r["source_files_read"] == ["/repo/src/Foo.java"]
        assert r["source_attribution"] == "full"

    def test_parseable_bash_read_carries_paths(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "sed -n 10,20p src/main/App.java"}}])
        r = trace_metrics.extract(t)
        assert "src/main/App.java" in r["source_files_read"]
        assert r["source_attribution"] == "full"

    def test_unparseable_bash_read_flags_partial(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "cat $F"}}])
        r = trace_metrics.extract(t)
        assert r["source_attribution"] == "partial"

    def test_grep_event_carries_query_and_matches(self, tmp_path):
        t = _trace(
            tmp_path,
            [{"type": "tool_use", "id": "t1", "name": "Grep",
              "input": {"pattern": "RadiusService"}}],
            results=[{"type": "tool_result", "tool_use_id": "t1",
                      "content": "src/a/B.java:12: RadiusService x\n"
                                 "src/c/D.java:9: new RadiusService()"}])
        r = trace_metrics.extract(t)
        ev = [e for e in r["events"] if e.get("tool") == "Grep"][0]
        assert ev["query"] == "RadiusService"
        assert ev["match_count"] == 2
        assert "src/a/B.java" in ev["matches"]
        # searches are not content reads
        assert r["source_files_read"] == []

    def test_wiki_page_read_is_not_a_source_file(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Read",
             "input": {"file_path":
                       "/h/.claude/skills/prelude/pages/k/gui/page-1.md"}}])
        r = trace_metrics.extract(t, wiki_key="k")
        assert r["source_files_read"] == []
        assert r["wiki_pages_read_observed"] == ["gui/page-1.md"]


class TestBashAttribution:
    def test_search_only_bash_is_not_partial(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "grep -rn RadiusService src/ | head -5"}}])
        r = trace_metrics.extract(t)
        assert r["source_attribution"] == "full"
        evs = [e for e in r["events"] if e["kind"] == "source_read"]
        assert len(evs) == 1 and "unattributed" not in evs[0]

    def test_mixed_wiki_and_source_read_records_source(self, tmp_path):
        cmd = ("cat /h/.claude/skills/prelude/pages/k/gui/page-1.md "
               "src/main/App.java")
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": cmd}}])
        r = trace_metrics.extract(t, wiki_key="k")
        assert "src/main/App.java" in r["source_files_read"]
        assert r["wiki_pages_read_observed"] == ["gui/page-1.md"]
        assert r["source_attribution"] == "full"

    def test_redirect_target_and_var_are_not_paths(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "cat $SRC > /tmp/out.txt"}}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == []
        assert r["source_attribution"] == "partial"

    def test_sed_expression_is_not_a_path(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "sed -n 10,20p src/main/App.java"}}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == ["src/main/App.java"]

    def test_flag_values_are_not_paths(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "head -n 5 src/App.java"}}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == ["src/App.java"]

    def test_sed_e_flag_keeps_the_input_file(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "sed -e s/foo/bar/ src/App.java"}}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == ["src/App.java"]

    def test_wiki_read_does_not_suppress_sibling_search(self, tmp_path):
        cmd = ("cat /h/.claude/skills/prelude/pages/k/gui/p.md; "
               "rg RadiusService src/")
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": cmd}}])
        r = trace_metrics.extract(t, wiki_key="k")
        kinds = [(e["kind"], e.get("tool")) for e in r["events"]]
        assert ("page_read", None) in kinds
        assert ("source_read", "bash") in kinds
        assert r["source_attribution"] == "full"

    def test_attached_and_long_flag_values(self, tmp_path):
        for cmd in ("sed -es/foo/bar/ src/App.java",
                    "head --lines 5 src/App.java",
                    "head -n5 src/App.java"):
            t = _trace(tmp_path, [
                {"type": "tool_use", "id": "t1", "name": "Bash",
                 "input": {"command": cmd}}])
            r = trace_metrics.extract(t)
            assert r["source_files_read"] == ["src/App.java"], cmd

    def test_wiki_read_does_not_mask_unresolved_source_read(self, tmp_path):
        cmd = ("cat /h/.claude/skills/prelude/pages/k/gui/p.md; cat $SRC")
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": cmd}}])
        r = trace_metrics.extract(t, wiki_key="k")
        assert r["source_attribution"] == "partial"
        assert r["wiki_pages_read_observed"] == ["gui/p.md"]

    def test_wiki_var_read_stays_clean(self, tmp_path):
        cmd = ("P=/h/.claude/skills/prelude/pages/k; cat $P/gui/p.md")
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": cmd}}])
        r = trace_metrics.extract(t, wiki_key="k")
        assert r["source_attribution"] == "full"
        assert r["wiki_pages_read_observed"] == ["gui/p.md"]

    def test_source_dir_named_pages_still_counts(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "cat src/pages/Foo.java"}}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == ["src/pages/Foo.java"]

    def test_awk_long_file_option_keeps_input(self, tmp_path):
        t = _trace(tmp_path, [
            {"type": "tool_use", "id": "t1", "name": "Bash",
             "input": {"command": "awk --file=prog.awk src/App.java"}}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == ["src/App.java"]

    def test_failed_read_does_not_count(self, tmp_path):
        t = _trace(
            tmp_path,
            [{"type": "tool_use", "id": "t1", "name": "Read",
              "input": {"file_path": "/repo/gone.java"}}],
            results=[{"type": "tool_result", "tool_use_id": "t1",
                      "is_error": True, "content": "no such file"}])
        r = trace_metrics.extract(t)
        assert r["source_files_read"] == []


def _write_record(run_dir, qid, rep, arm, status="ok", src_events=0,
                  attribution="full", input_total=1000, duration=10.0):
    d = os.path.join(run_dir, "cells", qid, f"arm-{arm}", f"r{rep}")
    os.makedirs(d, exist_ok=True)
    rec = {"status": status,
           "cell": {"qid": qid, "rep": rep, "arm": arm},
           "events": [{"kind": "source_read", "ok": True}] * src_events,
           "source_attribution": attribution,
           "usage": {"output_tokens": 100, "input_tokens": input_total,
                     "cache_creation_input_tokens": 0,
                     "cache_read_input_tokens": 0},
           "duration_seconds": duration,
           "answer_chars": 500,
           "wiki_pages_read_observed": []}
    with open(os.path.join(d, "record.json"), "w") as f:
        json.dump(rec, f)


def _write_plan(run_dir, cells):
    with open(os.path.join(run_dir, "plan.json"), "w") as f:
        json.dump([{"qid": q, "rep": r, "arm": a} for (q, r, a) in cells], f)


class TestAbContrast:
    def test_paired_contrast_and_input_reduction(self, tmp_path):
        rd = str(tmp_path)
        cells = []
        for i in range(4):
            q = f"q{i}"
            for arm, tokens in (("A", 1000), ("B", 600)):
                _write_record(rd, q, 0, arm, input_total=tokens,
                              src_events=3 if arm == "A" else 1)
                cells.append((q, 0, arm))
        _write_plan(rd, cells)
        rep = ab_contrast_report(rd, "A", "B")
        assert rep["n_pairs"] == 4
        assert rep["coverage_complete"] is True
        red = rep["input_reduction"]["ci"]
        assert abs(red["mean"] - 0.4) < 1e-9
        assert rep["metrics"]["src_reads"]["ci"]["mean"] == -2.0

    def test_identical_arms_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            ab_contrast_report(str(tmp_path), "A", "A")

    def test_failed_cells_break_coverage(self, tmp_path):
        rd = str(tmp_path)
        _write_record(rd, "q0", 0, "A")
        _write_record(rd, "q0", 0, "B", status="error")
        _write_plan(rd, [("q0", 0, "A"), ("q0", 0, "B")])
        rep = ab_contrast_report(rd, "A", "B")
        assert rep["n_pairs"] == 0
        assert rep["coverage_complete"] is False
        assert rep["coverage"]["B"]["not_ok"] == 1

    def test_legacy_records_excluded_from_src_reads_only(self, tmp_path):
        rd = str(tmp_path)
        _write_record(rd, "q0", 0, "A", attribution=None)
        _write_record(rd, "q0", 0, "B")
        for q in ("q1", "q2"):
            _write_record(rd, q, 0, "A")
            _write_record(rd, q, 0, "B")
        rep = ab_contrast_report(rd, "A", "B")
        m = rep["metrics"]["src_reads"]
        assert m["excluded_unknown_attribution"] == 1
        # duration metric keeps all 3 pairs
        assert rep["metrics"]["duration_seconds"]["ci"]["n_pairs"] == 3

    def test_coverage_compares_sets_not_counts(self, tmp_path):
        rd = str(tmp_path)
        _write_record(rd, "q1", 0, "A")   # ran the WRONG cell
        _write_record(rd, "q0", 0, "B")
        _write_plan(rd, [("q0", 0, "A"), ("q0", 0, "B")])
        rep = ab_contrast_report(rd, "A", "B")
        assert rep["coverage_complete"] is False

    def test_single_question_yields_no_inferential_ci(self, tmp_path):
        rd = str(tmp_path)
        for rep_i in range(3):
            _write_record(rd, "q0", rep_i, "A")
            _write_record(rd, "q0", rep_i, "B")
        rep = ab_contrast_report(rd, "A", "B")
        ci = rep["metrics"]["duration_seconds"]["ci"]
        assert ci.get("insufficient_clusters") == 1
        assert "ci_lo" not in ci


class TestMergeAbRuns:
    def _mk_run(self, base, name, arm_cells):
        rd = os.path.join(str(base), name)
        for (q, rep, arm) in arm_cells:
            d = os.path.join(rd, "cells", q, f"arm-{arm}", f"r{rep}")
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "record.json"), "w") as f:
                json.dump({"status": "ok",
                           "cell": {"qid": q, "rep": rep, "arm": arm},
                           "usage": {"input_tokens": 10, "output_tokens": 1},
                           "duration_seconds": 1.0, "answer_chars": 10,
                           "source_attribution": "full", "events": [],
                           "wiki_pages_read_observed": []}, f)
        return rd

    def test_merge_relabels_and_reconciles(self, tmp_path):
        sys.path.insert(0, os.path.abspath(
            os.path.join(_EVALS, "scripts")))
        import merge_ab_runs
        ra = self._mk_run(tmp_path, "runA",
                          [("q0", 0, "skill"), ("q0", 0, "noskill")])
        rb = self._mk_run(tmp_path, "runB", [("q0", 0, "skill")])
        out = os.path.join(str(tmp_path), "merged")
        counts = merge_ab_runs.merge(ra, "armA", rb, "armB", out)
        assert counts == {"armA": 1, "armB": 1, "noskill": 1}
        rep = ab_contrast_report(out, "armA", "armB")
        assert rep["n_pairs"] == 1
        assert rep["coverage_complete"] is True

    def test_merge_refuses_same_arm_and_dirty_out(self, tmp_path):
        ra = self._mk_run(tmp_path, "runA", [("q0", 0, "skill")])
        sys.path.insert(0, os.path.abspath(
            os.path.join(_EVALS, "scripts")))
        import merge_ab_runs
        with pytest.raises(SystemExit):
            merge_ab_runs.merge(ra, "same", ra, "same",
                                os.path.join(str(tmp_path), "m1"))


class TestUsageExtraction:
    def test_flat_usage_keeps_input_tokens(self, tmp_path):
        lines = [
            {"type": "system", "subtype": "init", "model": "sonnet"},
            {"type": "result", "subtype": "success", "result": "ans",
             "usage": {"input_tokens": 100, "output_tokens": 10}},
        ]
        p = tmp_path / "t.jsonl"
        p.write_text("\n".join(json.dumps(x) for x in lines))
        r = trace_metrics.extract(str(p))
        assert r["usage"]["input_tokens"] == 100


class TestClusterBootstrap:
    def test_deterministic_under_seed(self):
        d = {"q1": [1.0, 2.0], "q2": [3.0], "q3": [-1.0, 0.5]}
        a = cluster_bootstrap_ci(d, n_boot=500, seed=7)
        b = cluster_bootstrap_ci(d, n_boot=500, seed=7)
        assert a == b

    def test_ci_brackets_mean_and_counts_clusters(self):
        d = {f"q{i}": [float(i % 3)] for i in range(12)}
        ci = cluster_bootstrap_ci(d, n_boot=2000, seed=1)
        assert ci["ci_lo"] <= ci["mean"] <= ci["ci_hi"]
        assert ci["n_questions"] == 12
        assert ci["n_pairs"] == 12

    def test_empty_returns_none(self):
        assert cluster_bootstrap_ci({}) is None

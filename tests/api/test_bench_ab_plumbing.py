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
from prelude_bench.analysis import cluster_bootstrap_ci  # noqa: E402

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

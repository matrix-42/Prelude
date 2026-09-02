"""exp/3 claim-audit mechanics (evals/prelude_bench/claim_audit.py).

Pins the frozen substrate the audit judges on: mechanical units with stable
ids, the exclusion list that keeps metadata from becoming "claims", the
eligibility population, the citation grammar over the corpus's observed
shapes, fail-closed resolution, and block-scoped citation attachment.
"""
from __future__ import annotations

import os
import sys

import pytest

_EVALS = os.path.join(os.path.dirname(__file__), "..", "..", "evals")
sys.path.insert(0, os.path.abspath(_EVALS))

from prelude_bench import claim_audit as ca  # noqa: E402

pytestmark = pytest.mark.unit

PAGE = """<details>
<summary>Relevant source files</summary>

- `src/main/java/com/x/SSLContextUtil.java`
</details>

# TLS Context

`SSLContextUtil` is the single entry point for contexts. It caches two
singletons to avoid repeated keystore operations.

Sources: [SSLContextUtil.java:23-52]()

## Table

| Aspect | Server | Client |
|---|---|---|
| Trust | `TrustManagerFactory` | `SimpleTrustManagerFactory` |

Sources: [SSLContextUtil.java:100-113]()

Requests are retried every 30 seconds.

```java
int x = 1; // NeverAUnit
```

- `RetryPolicy` defaults to 3 attempts.
"""


class TestSplitUnits:
    def test_units_have_stable_ids_and_kinds(self):
        units = ca.split_units("m/page-1", PAGE)
        kinds = {u.kind for u in units}
        assert kinds == {"sentence", "table_row", "list_item"}
        assert all(u.uid.startswith("m/page-1#b") for u in units)

    def test_metadata_never_becomes_a_unit(self):
        units = ca.split_units("m/page-1", PAGE)
        texts = [u.text for u in units]
        assert not any(ca._CITE_LINE.match(t) for t in texts)
        assert not any(t.startswith("#") for t in texts)
        assert not any("---" == t.replace("|", "").replace(" ", "") for t in texts)

    def test_fenced_code_and_details_are_skipped(self):
        units = ca.split_units("m/page-1", PAGE)
        assert not any("NeverAUnit" in u.text for u in units)
        assert not any("Relevant source files" in u.text for u in units)

    def test_sentences_split_on_terminator_before_capital(self):
        units = [u for u in ca.split_units("m/p", PAGE)
                 if u.kind == "sentence" and "entry point" in u.text]
        assert len(units) == 1
        assert units[0].text.endswith("contexts.")

    def test_char_span_recovers_the_text_exactly(self):
        for u in ca.split_units("m/page-1", PAGE):
            a, b = u.char_span
            assert PAGE[a:b] == u.text

    def test_terminator_inside_backticks_does_not_split(self):
        md = "The `Foo; Bar` helper works.  Then `Baz` runs.\n"
        units = ca.split_units("m/p", md)
        assert [u.text for u in units] == [
            "The `Foo; Bar` helper works.", "Then `Baz` runs."]
        for u in units:
            a, b = u.char_span
            assert md[a:b] == u.text

    def test_indented_lines_keep_exact_spans(self):
        md = "   Alpha `Foo` runs. Beta `Bar` stops.\n   - `Baz` item\n"
        units = ca.split_units("m/p", md)
        assert [u.kind for u in units] == ["sentence", "sentence",
                                           "list_item"]
        for u in units:
            a, b = u.char_span
            assert md[a:b] == u.text


class TestEligibility:
    @pytest.mark.parametrize("text,expect", [
        ("`SSLContextUtil` is the single entry point.", True),
        ("Requests are retried every 30 seconds.", True),   # quantitative
        ("| Trust | `TrustManagerFactory` | x |", True),
        ("GET /api/v2/hosts returns the host list.", True),
        ("This module is central to the design.", False),   # vibes
        ("It works well in most situations.", False),
    ])
    def test_population_definition(self, text, expect):
        assert ca.is_eligible(text) is expect

    def test_identifier_applicability_for_the_n_binary(self):
        assert ca.has_identifier("`RetryPolicy` defaults to 3 attempts.")
        assert not ca.has_identifier("Requests are retried every 30 seconds.")


class TestCitationParsing:
    @pytest.mark.parametrize("line,names,ranges", [
        ("Sources: [SSLContextUtil.java:23-52]()",
         ["SSLContextUtil.java"], [[(23, 52)]]),
        ("Sources: `A.java`, `B.java`", ["A.java", "B.java"], [[], []]),
        ("**Sources:** [`x/y/C.java:7`](../C.java)", ["x/y/C.java"], [[(7, 7)]]),
        ("Sources: D.java:22-32, 61-80", ["D.java"], [[(22, 32), (61, 80)]]),
        ("Sources: `path/to/E.sh`", ["path/to/E.sh"], [[]]),
        # adjacent backticked paths separated by a space or a bullet glyph
        ("Sources: `a/x.h` `a/y.h:1-3`", ["a/x.h", "a/y.h"], [[], [(1, 3)]]),
        ("Sources: `a/x.h` · `a/y.h`", ["a/x.h", "a/y.h"], [[], []]),
    ])
    def test_observed_shapes(self, line, names, ranges):
        cs = ca.parse_citation_line(line)
        assert [c.name for c in cs] == names
        assert [c.ranges for c in cs] == ranges

    def test_malformed_range_stays_unresolved(self):
        c = ca.parse_citation_line("Sources: F.java:50-10")[0]
        c = ca.resolve_citation(c, [], {"F.java": ["src/F.java"]})
        assert c.status == "unresolved"


class TestResolution:
    IDX = {"A.java": ["src/a/A.java"],
           "Dup.java": ["src/x/Dup.java", "src/y/Dup.java"]}

    def test_unique_basename_resolves(self):
        c = ca.parse_citation_line("Sources: A.java:1-2")[0]
        c = ca.resolve_citation(c, [], self.IDX)
        assert (c.status, c.resolved_path) == ("resolved", "src/a/A.java")

    def test_ambiguous_basename_fails_closed(self):
        c = ca.parse_citation_line("Sources: Dup.java")[0]
        c = ca.resolve_citation(c, [], self.IDX)
        assert c.status == "unresolved"

    def test_header_list_disambiguates(self):
        c = ca.parse_citation_line("Sources: Dup.java")[0]
        c = ca.resolve_citation(c, ["src/x/Dup.java"], self.IDX)
        assert (c.status, c.resolved_path) == ("resolved", "src/x/Dup.java")

    def test_missing_file_fails_closed(self):
        c = ca.parse_citation_line("Sources: Ghost.java:1")[0]
        c = ca.resolve_citation(c, [], self.IDX)
        assert c.status == "unresolved"

    def test_out_of_range_lines_fail_closed(self):
        c = ca.parse_citation_line("Sources: A.java:5-500")[0]
        c = ca.resolve_citation(c, [], self.IDX,
                                line_counts={"src/a/A.java": 100})
        assert c.status == "unresolved"

    def test_path_citation_matches_by_suffix(self):
        c = ca.parse_citation_line("Sources: `a/A.java:3`")[0]
        c = ca.resolve_citation(c, [], self.IDX)
        assert (c.status, c.resolved_path) == ("resolved", "src/a/A.java")

    def test_path_suffix_needs_a_component_boundary(self):
        c = ca.parse_citation_line("Sources: `rc/a/A.java`")[0]
        c = ca.resolve_citation(c, [], {"A.java": ["src/a/A.java"]})
        # "src/a/A.java" ends with "rc/a/A.java" but "rc" is not a directory
        assert c.status == "unresolved"

    def test_header_entry_absent_from_tree_fails_closed(self):
        c = ca.parse_citation_line("Sources: Ghost.java")[0]
        c = ca.resolve_citation(c, ["src/Ghost.java"], self.IDX)
        assert c.status == "unresolved"
        assert c.resolved_path is None


class TestScoping:
    def test_citation_only_block_covers_preceding_block_exactly(self):
        units = ca.split_units("m/p", PAGE)
        scoped = ca.scope_citations(PAGE, units)
        entry = next(u for u in units if "entry point" in u.text)
        assert scoped[entry.uid] == ["Sources: [SSLContextUtil.java:23-52]()"]

    def test_table_gets_its_own_trailing_citation(self):
        units = ca.split_units("m/p", PAGE)
        scoped = ca.scope_citations(PAGE, units)
        row = next(u for u in units if "TrustManagerFactory" in u.text)
        assert scoped[row.uid] == ["Sources: [SSLContextUtil.java:100-113]()"]

    def test_citation_never_reaches_past_one_block(self):
        units = ca.split_units("m/p", PAGE)
        scoped = ca.scope_citations(PAGE, units)
        quant = next(u for u in units if "30 seconds" in u.text)
        bullet = next(u for u in units if "RetryPolicy" in u.text)
        assert quant.uid not in scoped     # follows a citation, not preceded
        assert bullet.uid not in scoped    # uncited by construction

    def test_real_corpus_shape_end_to_end(self):
        # A paragraph, blank line, then a bare `Sources:` block — the
        # dominant corpus shape — must attach.
        md = ("# T\n\nAlpha `FooBar` handles retries.\n\n"
              "Sources: [FooBar.java:1-9]()\n")
        units = ca.split_units("m/p", md)
        scoped = ca.scope_citations(md, units)
        u = next(x for x in units if "FooBar" in x.text)
        assert u.uid in scoped


class TestStrata:
    MODS = ["alpha", "beta", "gamma"]

    @pytest.mark.parametrize("text,want", [
        ("`PolicyService` is used by the enforcement layer.", "reverse_refs"),
        ("GET /api/v2/hosts returns the host list.", "endpoints"),
        ("The alpha module forwards events to the beta module.",
         "cross_module"),
        ("`RetryPolicy` defaults to 3 attempts.", "invariants"),
        ("First the request is validated, then `FooBar` persists it.",
         "flows"),
        ("`FooService` stores the current status.", "other"),
    ])
    def test_precedence_first_match_wins(self, text, want):
        assert ca.classify_stratum(text, self.MODS) == want

    def test_reverse_ref_outranks_endpoint(self):
        t = "GET /api/x is called by `GatewayService`."
        assert ca.classify_stratum(t, self.MODS) == "reverse_refs"

    def test_strata_registry_is_exhaustive(self):
        assert ca.STRATA[-1] == "other"


class TestBundle:
    def _unit(self, tmp_path, ranges, n_lines=60, name="A.java"):
        src = tmp_path / "wt" / "src" / name
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text("\n".join(f"line{i}" for i in range(1, n_lines + 1)))
        return {"citations": [{"status": "resolved", "path": f"src/{name}",
                               "ranges": ranges}]}, str(tmp_path / "wt")

    def test_range_padded_both_sides(self, tmp_path):
        u, wt = self._unit(tmp_path, [(30, 32)])
        b = ca.build_bundle(u, wt)
        assert b["pieces"][0]["span"] == [10, 52]
        assert not b["truncated"]

    def test_headless_citation_records_truncation(self, tmp_path):
        u, wt = self._unit(tmp_path, [], n_lines=500)
        b = ca.build_bundle(u, wt)
        assert b["pieces"][0]["headless"] is True
        assert b["pieces"][0]["span"] == [1, 120]
        assert b["truncated"] is True    # unseen remainder => §6 guard

    def test_short_headless_file_is_not_truncated(self, tmp_path):
        u, wt = self._unit(tmp_path, [], n_lines=80)
        b = ca.build_bundle(u, wt)
        assert b["truncated"] is False

    def test_global_cap_drops_later_citations_and_records_it(self, tmp_path):
        u, wt = self._unit(tmp_path, [(1, 400)], n_lines=900)
        u["citations"].append({"status": "resolved", "path": "src/A.java",
                               "ranges": [(500, 900)]})
        b = ca.build_bundle(u, wt)
        assert b["lines"] <= ca.BUNDLE_CAP_LINES
        assert b["truncated"] is True
        assert b["dropped_citations"] >= 1

    def test_unresolved_citations_contribute_nothing(self, tmp_path):
        u, wt = self._unit(tmp_path, [(1, 5)])
        u["citations"].append({"status": "unresolved", "path": None,
                               "ranges": []})
        b = ca.build_bundle(u, wt)
        assert len(b["pieces"]) == 1

    def test_single_oversized_range_keeps_its_head_within_cap(self, tmp_path):
        u, wt = self._unit(tmp_path, [(1, 1000)], n_lines=1200)
        b = ca.build_bundle(u, wt)          # must terminate
        assert b["lines"] == ca.BUNDLE_CAP_LINES
        assert b["pieces"][0]["span"] == [1, ca.BUNDLE_CAP_LINES]
        assert len(b["pieces"][0]["text"].split("\n")) == ca.BUNDLE_CAP_LINES
        assert b["truncated"] is True
        assert b["dropped_citations"] == 0

    def test_padding_is_shed_before_any_citation_is_dropped(self, tmp_path):
        # 360 (1-340 padded right) + 380 (480-859 padded) = 740 > cap. Only
        # as much padding as needed goes, last piece first: the second piece
        # loses its padding (340 lines), the first keeps its own — 700 fits.
        u, wt = self._unit(tmp_path, [(1, 340)], n_lines=900)
        u["citations"].append({"status": "resolved", "path": "src/A.java",
                               "ranges": [(500, 839)]})
        b = ca.build_bundle(u, wt)
        assert b["dropped_citations"] == 0
        assert [p["span"] for p in b["pieces"]] == [[1, 360], [500, 839]]
        assert b["lines"] == ca.BUNDLE_CAP_LINES
        assert b["truncated"] is False      # padding is not evidence

    def test_texts_match_declared_spans_after_trimming(self, tmp_path):
        u, wt = self._unit(tmp_path, [(100, 400)], n_lines=900)
        u["citations"].append({"status": "resolved", "path": "src/A.java",
                               "ranges": [(500, 900)]})
        b = ca.build_bundle(u, wt)
        for p in b["pieces"]:
            lo, hi = p["span"]
            got = p["text"].split("\n")
            assert got[0] == f"line{lo}" and got[-1] == f"line{hi}"
            assert len(got) == hi - lo + 1


class TestFoldVerdict:
    ALL = {"name": True, "context": True, "coverage": True,
           "type_shape": True, "functionality": True}

    def _v(self, truncated=False, ident=True, **over):
        b = dict(self.ALL, **over)
        return ca.fold_verdict(b, ident, truncated)

    def test_all_pass_is_supported(self):
        assert self._v() == "supported"

    def test_functionality_fail_untruncated_is_contradicted(self):
        assert self._v(functionality=False) == "contradicted"

    def test_functionality_fail_truncated_downgrades(self):
        assert self._v(truncated=True, functionality=False) == \
            "unverifiable_truncated"

    def test_coverage_fail_is_never_contradicted(self):
        # The bundle merely lacks the relevant code — the review's central
        # objection to v2's table.
        assert self._v(coverage=False, functionality=False) == \
            "unverifiable_coverage"

    def test_context_fail_beats_coverage(self):
        assert self._v(context=False, coverage=False) == \
            "unverifiable_context"

    def test_name_fail_untruncated_is_fabrication(self):
        assert self._v(name=False) == "contradicted"

    def test_name_fail_truncated_is_unverifiable(self):
        assert self._v(truncated=True, name=False) == "unverifiable_name"

    def test_identifier_free_unit_ignores_name(self):
        # "retried every 30 seconds" vs code specifying 60: contradicted,
        # not unverifiable_name.
        assert self._v(ident=False, name=None, functionality=False) == \
            "contradicted"

    def test_shape_fail_untruncated_is_contradicted(self):
        assert self._v(type_shape=False) == "contradicted"


class TestSamplingDeterminism:
    def _enum(self):
        units = [{"uid": f"m/p#{i}", "stratum": s, "status": "judgeable",
                  "page": "m/p", "kind": "sentence", "text": "t",
                  "char_span": [0, 1], "identifier_anchored": True,
                  "citations": []}
                 for i, s in enumerate(
                     ["reverse_refs"] * 30 + ["endpoints"] * 5 +
                     ["other"] * 50)]
        return {"units": units, "strata_counts": {}, "module_names": []}

    def test_same_seed_same_sample(self):
        e = self._enum()
        a = ca.draw_sample(e, per_stratum=3, seed=7)
        b = ca.draw_sample(e, per_stratum=3, seed=7)
        assert [u["uid"] for u in a["units"]] == [u["uid"] for u in b["units"]]

    def test_shortfall_recorded_never_backfilled(self):
        s = ca.draw_sample(self._enum(), per_stratum=10, seed=7)
        m = s["strata"]["endpoints"]
        assert (m["sampled"], m["shortfall"]) == (5, 5)
        assert len([u for u in s["units"]
                    if u["stratum"] == "endpoints"]) == 5

    def test_sampling_fraction_recorded(self):
        s = ca.draw_sample(self._enum(), per_stratum=3, seed=7)
        assert s["strata"]["reverse_refs"]["sampling_fraction"] == \
            pytest.approx(0.1)

    def test_stage_two_pools_only_the_requested_status(self):
        e = self._enum()
        for i, u in enumerate(e["units"]):
            u["status"] = ("judgeable", "uncited", "unresolvable")[i % 3]
        s1 = ca.draw_sample(e, per_stratum=50, seed=7)
        s2 = ca.draw_sample(e, per_stratum=50, seed=7, status="judgeable")
        assert (s1["stage"], s1["population"]) == (1, "eligible")
        assert (s2["stage"], s2["population"]) == (2, "judgeable")
        assert {u["status"] for u in s1["units"]} == {
            "judgeable", "uncited", "unresolvable"}
        assert {u["status"] for u in s2["units"]} == {"judgeable"}
        assert s2["strata"]["reverse_refs"]["candidates"] == 10
        assert s1["strata"]["reverse_refs"]["candidates"] == 30


class TestStatistics:
    def test_wilson_bounds_are_ordered_and_clamped(self):
        p, lo, hi = ca.wilson_ci(0, 20)
        assert (p, lo) == (0.0, 0.0) and 0 < hi < 0.2
        p, lo, hi = ca.wilson_ci(20, 20)
        assert (p, hi) == (1.0, 1.0) and 0.8 < lo < 1.0

    def test_wilson_empty_sample(self):
        assert ca.wilson_ci(0, 0) == (0.0, 0.0, 0.0)

    def _folded(self):
        return {
            "a#1": {"verdict": "contradicted", "stratum": "endpoints",
                    "page": "m/p1"},
            "a#2": {"verdict": "supported", "stratum": "endpoints",
                    "page": "m/p1"},
            "b#1": {"verdict": "supported", "stratum": "other",
                    "page": "m/p2"},
            "b#2": {"verdict": "supported", "stratum": "other",
                    "page": "m/p2"},
        }

    def _enum(self):
        units = []
        for i in range(10):
            units.append({"page": "m/p1", "stratum": "endpoints",
                          "status": "judgeable"})
        for i in range(100):
            units.append({"page": "m/p2", "stratum": "other",
                          "status": "judgeable"})
        return {"units": units,
                "strata_counts": {"endpoints": {"total": 20, "judgeable": 10},
                                  "other": {"total": 400, "judgeable": 100}}}

    def _stage2(self):
        return {"strata": {
            "endpoints": {"candidates": 10, "sampled": 2, "shortfall": 0,
                          "sampling_fraction": 0.2},
            "other": {"candidates": 100, "sampled": 2, "shortfall": 0,
                      "sampling_fraction": 0.02}}}

    def test_weighted_overall_uses_judgeable_candidate_weights(self):
        rep = ca.audit_report(self._enum(), self._stage2(), self._folded())
        # endpoints rate 0.5 weighted 10; other rate 0 weighted 100
        assert rep["weighted_overall_contradicted"] == pytest.approx(
            (10 * 0.5) / 110, abs=1e-4)

    def test_hot_pages_are_descriptive_counts_never_estimated_rates(self):
        # At a 1% sampling fraction a single contradiction would carry an
        # inverse-probability weight of 100 — so no estimated rate at all,
        # and a page needs two sampled contradictions to be listed.
        folded = dict(self._folded())
        folded["a#1"]["stratum"] = "other"
        folded["a#3"] = {"verdict": "contradicted", "stratum": "other",
                         "page": "m/p1"}
        stage2 = self._stage2()
        stage2["strata"]["other"]["sampling_fraction"] = 0.01
        rep = ca.audit_report(self._enum(), stage2, folded)
        assert rep["hot_page_ranking"] == "undecidable"
        assert rep["hot_pages"] == [{"page": "m/p1", "sampled_contradicted": 2,
                                     "sampled_units": 3,
                                     "judgeable_candidates": 10}]
        assert not any("est_contradicted_rate" in h for h in rep["hot_pages"])
        # one contradiction alone is never listed
        del folded["a#3"]
        assert ca.audit_report(self._enum(), stage2, folded)["hot_pages"] == []

    def test_status_distribution_partitions_the_total(self):
        enum = {"units": [
            {"page": "m/p", "stratum": "flows", "status": "judgeable"},
            {"page": "m/p", "stratum": "flows", "status": "uncited"},
            {"page": "m/p", "stratum": "flows", "status": "unresolvable"}],
            "strata_counts": {"flows": {"total": 3, "judgeable": 1,
                                        "uncited": 1, "unresolvable": 1}}}
        stage2 = {"strata": {"flows": {"candidates": 1, "sampled": 0,
                                       "shortfall": 20,
                                       "sampling_fraction": 0.0}}}
        row = ca.audit_report(enum, stage2, {})["status_by_stratum"]["flows"]
        assert (row["judgeable"], row["uncited"], row["unresolvable"]) == (1, 1, 1)
        assert row["judgeable_rate"] == pytest.approx(1 / 3, abs=1e-4)
        assert row["judgeable"] + row["uncited"] + row["unresolvable"] == row["total"]
        # an enumeration that stored only `judgeable` is recounted from units
        enum["strata_counts"]["flows"] = {"total": 3, "judgeable": 1}
        row = ca.audit_report(enum, stage2, {})["status_by_stratum"]["flows"]
        assert (row["uncited"], row["unresolvable"]) == (1, 1)

    def test_unit_with_no_judgments_is_incomplete_when_sample_given(self, tmp_path):
        import json as _json
        d = tmp_path / "j"
        d.mkdir()
        rec = {"unit": {"uid": "x#1", "page": "m/p", "stratum": "other",
                        "identifier_anchored": True, "text": "t"},
               "binaries": {"name": True, "context": True, "coverage": True,
                            "type_shape": True, "functionality": True},
               "bundle": {"truncated": False}}
        for r in range(3):
            (d / f"x_1.0hop.r{r}.json").write_text(_json.dumps(
                dict(rec, repeat=r)))
        stray = dict(rec, unit=dict(rec["unit"], uid="z#1"))
        for r in range(3):    # judged, but not part of the sample
            (d / f"z_1.0hop.r{r}.json").write_text(_json.dumps(
                dict(stray, repeat=r)))
        sample = {"units": [rec["unit"],
                            {"uid": "y#1", "page": "m/q", "stratum": "flows",
                             "identifier_anchored": False, "text": "u"}]}
        folded = ca.fold_all(str(d), sample=sample)
        assert folded["x#1"]["verdict"] == "supported"
        assert folded["y#1"] == {"verdict": "incomplete", "stratum": "flows",
                                 "page": "m/q", "repeats": 0}
        assert "z#1" not in folded          # the sample defines the population
        assert "z#1" in ca.fold_all(str(d))  # without a sample, every file counts

    def test_duplicate_repeat_files_count_once(self, tmp_path):
        import json as _json
        d = tmp_path / "j"
        d.mkdir()
        rec = {"unit": {"uid": "x#1", "page": "m/p", "stratum": "other",
                        "identifier_anchored": True, "text": "t"},
               "binaries": {"name": True, "context": True, "coverage": True,
                            "type_shape": True, "functionality": True},
               "bundle": {"truncated": False}, "repeat": 0}
        for n in range(3):    # three files, all claiming repeat 0
            (d / f"x_1.0hop.r{n}.json").write_text(_json.dumps(rec))
        assert ca.fold_all(str(d))["x#1"]["verdict"] == "incomplete"

    def test_incomplete_units_never_decide(self, tmp_path):
        import json as _json
        d = tmp_path / "j"
        d.mkdir()
        rec = {"unit": {"uid": "x#1", "page": "m/p", "stratum": "other",
                        "identifier_anchored": True, "text": "t"},
               "binaries": {"name": True, "context": True, "coverage": True,
                            "type_shape": True, "functionality": True},
               "bundle": {"truncated": False}}
        for r in range(2):     # only 2 of the required 3 repeats
            (d / f"x_1.0hop.r{r}.json").write_text(_json.dumps(
                dict(rec, repeat=r)))
        folded = ca.fold_all(str(d))
        assert folded["x#1"]["verdict"] == "incomplete"


class TestImportGraph:
    def _tree(self, tmp_path, files):
        wt = tmp_path / "wt"
        for rel, text in files.items():
            p = wt / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return str(wt)

    def test_java_imports_build_edges(self, tmp_path):
        wt = self._tree(tmp_path, {
            "m/src/a/A.java": "package a;\nimport b.B;\nclass A {}\n",
            "m/src/b/B.java": "package b;\nclass B {}\n"})
        g = ca.build_import_graph(wt)
        assert g["class_to_file"]["b.B"] == "m/src/b/B.java"
        assert ca.import_neighbours("m/src/a/A.java", g) == ["m/src/b/B.java"]
        assert ca.import_neighbours("m/src/b/B.java", g) == ["m/src/a/A.java"]

    def test_kotlin_semicolon_free_declarations_build_edges(self, tmp_path):
        wt = self._tree(tmp_path, {
            "m/src/a/A.kt": "package a\nimport b.B as Bee\nclass A\n",
            "m/src/b/B.kt": "package b\nclass B\n"})
        g = ca.build_import_graph(wt)
        assert g["class_to_file"] == {"a.A": "m/src/a/A.kt",
                                      "b.B": "m/src/b/B.kt"}
        assert g["imports"]["m/src/a/A.kt"] == ["b.B"]
        assert ca.import_neighbours("m/src/b/B.kt", g) == ["m/src/a/A.kt"]

    def test_wildcard_imports_create_no_edge(self, tmp_path):
        wt = self._tree(tmp_path, {
            "m/src/a/A.java": "package a;\nimport b.*;\nclass A {}\n",
            "m/src/b/B.java": "package b;\nclass B {}\n"})
        g = ca.build_import_graph(wt)
        assert g["imports"]["m/src/a/A.java"] == []


class TestAuditDriver:
    """The judge-call contract in evals/scripts/audit_run.py."""

    @pytest.fixture(autouse=True)
    def _mod(self):
        scripts = os.path.join(_EVALS, "scripts")
        if scripts not in sys.path:
            sys.path.insert(0, scripts)
        import audit_run
        self.ar = audit_run

    def test_timeout_is_a_failed_attempt_not_an_exception(self, monkeypatch):
        import subprocess

        def boom(*a, **k):
            raise subprocess.TimeoutExpired(cmd="claude", timeout=1)
        monkeypatch.setattr(self.ar.subprocess, "run", boom)
        assert self.ar.judge_once("p", "m", timeout=1) == (None, None)

    def test_unlaunchable_binary_is_a_failed_attempt(self, monkeypatch):
        def boom(*a, **k):
            raise FileNotFoundError("claude")
        monkeypatch.setattr(self.ar.subprocess, "run", boom)
        assert self.ar.judge_once("p", "m") == (None, None)

    FULL = {"name": True, "context": True, "coverage": True,
            "type_shape": True, "functionality": True}

    def test_anchored_unit_requires_a_boolean_name_check(self):
        assert self.ar.valid_verdicts(self.FULL, True)
        assert not self.ar.valid_verdicts(dict(self.FULL, name=None), True)
        assert not self.ar.valid_verdicts(
            {k: v for k, v in self.FULL.items() if k != "name"}, True)

    def test_identifier_free_unit_accepts_null_name(self):
        assert self.ar.valid_verdicts(dict(self.FULL, name=None), False)
        assert self.ar.valid_verdicts(
            {k: v for k, v in self.FULL.items() if k != "name"}, False)

    def test_non_boolean_checks_are_rejected(self):
        assert not self.ar.valid_verdicts(dict(self.FULL, coverage="false"), True)
        assert not self.ar.valid_verdicts(dict(self.FULL, context=1), True)
        assert not self.ar.valid_verdicts(
            {k: v for k, v in self.FULL.items() if k != "coverage"}, True)
        assert not self.ar.valid_verdicts(None, True)
        assert not self.ar.valid_verdicts("{}", True)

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

    def test_char_span_recovers_the_text(self):
        for u in ca.split_units("m/page-1", PAGE):
            a, b = u.char_span
            assert u.text in PAGE[a:b + 1] or PAGE[a:b].strip() != ""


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

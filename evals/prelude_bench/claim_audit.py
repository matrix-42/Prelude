"""exp/3 claim-audit mechanics: units, citations, resolution.

Everything here is deterministic, zero-LLM code — the frozen substrate the
audit judges on top of. Design contract: docs/research/
context-architecture-2026-08/exp3-design.md (v3).

- `split_units`   — mechanical claim units with stable ids (§2).
- `is_eligible`   — identifier-anchored or quantitative concreteness (§2).
- `parse_citation_line` / `resolve_citation` — the citation grammar over
  the 12 observed shapes, fail-closed resolution (§4).
- `scope_citations` — block-scoped attachment, never section-wide (§4).

Verdict folding and bundling build on these; they must not re-implement
any of it.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Units (§2)
# ---------------------------------------------------------------------------

# Lines that can never be claims, checked BEFORE eligibility: a citation
# line's own identifiers would otherwise qualify it as a "claim".
_CITE_LINE = re.compile(r"^\**\s*Sources?\s*:", re.I)
_HEADING = re.compile(r"^#{1,6}\s")
_TABLE_SEP = re.compile(r"^\|[\s:|-]+\|?\s*$")
_LINK_ONLY = re.compile(r"^\[?!?\[[^\]]*\]\([^)]*\)\]?\s*$")
_BANNER = re.compile(r"^>")

# Eligibility: a concrete identifier...
_IDENT = re.compile(
    r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+\b"      # CamelCase >= 2 humps
    r"|`[^`]+`"                                     # backticked symbol
    r"|\b(?:GET|POST|PUT|DELETE|PATCH)\s+/\S+"      # endpoint verb+path
    r"|/api/\S+"                                    # endpoint path
    r"|\b[a-z_]+(?:\.[a-z_]+){2,}\b")               # dotted constant
# ...or a quantitative assertion ("retried every 30 seconds" has no
# identifier but is concrete and falsifiable).
_QUANT = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:seconds?|minutes?|hours?|days?|ms|retries|times"
    r"|attempts?|entries|records|bytes|kb|mb|%)\b"
    r"|\bdefaults?\s+to\b|\bat\s+most\b|\bat\s+least\b|\bexactly\s+\d+",
    re.I)

_SENT_SPLIT = re.compile(r"(?<=[.;])\s+(?=[A-Z`])")


@dataclass(frozen=True)
class Unit:
    page: str            # module-qualified page id, e.g. "alpha/page-3"
    block_index: int
    unit_index: int
    char_span: tuple     # (start, end) within the page text
    kind: str            # sentence | table_row | list_item
    text: str

    @property
    def uid(self) -> str:
        return f"{self.page}#b{self.block_index}u{self.unit_index}"


def _blocks(page_md: str):
    """Yield (block_index, start_offset, block_text) for contiguous blocks,
    skipping fenced code and <details> wholesale."""
    lines = page_md.split("\n")
    i = 0
    bi = 0
    offset = 0
    offsets = []
    for l in lines:
        offsets.append(offset)
        offset += len(l) + 1
    while i < len(lines):
        line = lines[i]
        if re.match(r"^ {0,3}(`{3,}|~{3,})", line):
            fence = re.match(r"^ {0,3}(`{3,}|~{3,})", line).group(1)
            i += 1
            while i < len(lines):
                m = re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", lines[i])
                if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                    i += 1
                    break
                i += 1
            continue
        if line.lstrip().startswith("<details"):
            while i < len(lines) and "</details>" not in lines[i]:
                i += 1
            i += 1
            continue
        if not line.strip():
            i += 1
            continue
        start = i
        while i < len(lines) and lines[i].strip() and \
                not lines[i].lstrip().startswith("<details") and \
                not re.match(r"^ {0,3}(`{3,}|~{3,})", lines[i]):
            i += 1
        yield bi, offsets[start], "\n".join(lines[start:i])
        bi += 1


def split_units(page: str, page_md: str) -> list[Unit]:
    """Mechanical unit extraction. Excluded line kinds never become units."""
    out: list[Unit] = []
    for bi, boff, block in _blocks(page_md):
        ui = 0
        loff = boff
        for line in block.split("\n"):
            stripped = line.strip()
            advance = len(line) + 1
            if (not stripped or _CITE_LINE.match(stripped)
                    or _HEADING.match(stripped) or _TABLE_SEP.match(stripped)
                    or _LINK_ONLY.match(stripped) or _BANNER.match(stripped)):
                loff += advance
                continue
            if stripped.startswith("|"):
                out.append(Unit(page, bi, ui, (loff, loff + len(line)),
                                "table_row", stripped))
                ui += 1
            elif re.match(r"^[-*+]\s|^\d+\.\s", stripped):
                out.append(Unit(page, bi, ui, (loff, loff + len(line)),
                                "list_item", stripped))
                ui += 1
            else:
                pos = 0
                for sent in _SENT_SPLIT.split(stripped):
                    sent = sent.strip()
                    if sent:
                        out.append(Unit(page, bi, ui,
                                        (loff + pos, loff + pos + len(sent)),
                                        "sentence", sent))
                        ui += 1
                        pos += len(sent) + 1
            loff += advance
    return out


def is_eligible(unit_text: str) -> bool:
    """Identifier-anchored OR quantitative — the declared population (§2)."""
    return bool(_IDENT.search(unit_text) or _QUANT.search(unit_text))


def has_identifier(unit_text: str) -> bool:
    """Whether the N (name) binary is applicable for this unit (§6)."""
    return bool(_IDENT.search(unit_text))


# ---------------------------------------------------------------------------
# Citations (§4)
# ---------------------------------------------------------------------------

@dataclass
class Citation:
    raw: str
    name: str                    # basename or path as written
    ranges: list = field(default_factory=list)   # [(start, end)] 1-based
    resolved_path: Optional[str] = None
    status: str = "unresolved"   # resolved | unresolved


_RANGE = re.compile(r"(\d+)(?:\s*-\s*(\d+))?")


def parse_citation_line(line: str) -> list[Citation]:
    """Parse one `Sources:` line into citations.

    Covers the 12 observed shapes: optional bold markers, optional
    backticks, optional markdown-link wrapper, `:line` / `:a-b` /
    `:a-b, c-d` range lists, path or bare basename. Splits multiple
    citations on commas that do NOT continue a range list.
    """
    body = re.sub(r"^\**\s*Sources?\s*:\s*", "", line.strip(), flags=re.I)
    body = body.rstrip("*").strip()
    parts = []
    depth = 0
    cur = ""
    for ch in body:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        if ch == "," and depth == 0 and not re.search(r":[\d\s,-]*$", cur):
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)

    out = []
    for part in parts:
        p = part.strip()
        if not p:
            continue
        m = re.search(r"\[([^\]]+)\]\(([^)]*)\)", p)
        text = m.group(1) if m else p
        text = text.strip("`* ").strip()
        nm = re.match(r"([^:]+?)(?::([\d\s,-]+))?$", text)
        if not nm:
            out.append(Citation(raw=p, name=text))
            continue
        name = nm.group(1).strip().strip("`")
        ranges = []
        ok = True
        if nm.group(2):
            for rm in _RANGE.finditer(nm.group(2)):
                a = int(rm.group(1))
                b = int(rm.group(2)) if rm.group(2) else a
                if b < a or a < 1:
                    ok = False
                ranges.append((a, b))
        c = Citation(raw=p, name=name, ranges=ranges)
        if not ok:
            c.status = "unresolved"
            c.resolved_path = None
        out.append(c)
    return out


def resolve_citation(c: Citation, header_files: list[str],
                     tree_index: dict[str, list[str]],
                     line_counts: Optional[dict] = None) -> Citation:
    """Fail-closed resolution (§4).

    Order: exact path in the tree; page-header "Relevant source files"
    match on basename; unique basename in the tree. Ambiguity, absence,
    malformed or out-of-range lines all leave status `unresolved` — the
    audit refuses to guess which of 1,920 duplicated basenames was meant.
    """
    if any(b < a or a < 1 for a, b in c.ranges):
        return c
    base = os.path.basename(c.name)
    candidates: list[str] = []
    if "/" in c.name:
        candidates = [p for p in tree_index.get(base, []) if p.endswith(c.name)]
    if not candidates:
        hdr = [h for h in header_files if os.path.basename(h) == base]
        if len(hdr) == 1:
            candidates = [p for p in tree_index.get(base, [])
                          if p.endswith(hdr[0])] or hdr
    if not candidates:
        tree = tree_index.get(base, [])
        if len(tree) == 1:
            candidates = tree
    if len(candidates) != 1:
        return c
    path = candidates[0]
    if line_counts is not None:
        n = line_counts.get(path)
        if n is not None and any(b > n for _, b in c.ranges):
            return c
    c.resolved_path = path
    c.status = "resolved"
    return c


def scope_citations(page_md: str, units: list[Unit]) -> dict[str, list[str]]:
    """uid -> raw citation lines, block-scoped (§4).

    An inline citation covers exactly its own unit; a citation-only line
    covers every unit of the immediately preceding contiguous block; it
    never reaches further back.
    """
    out: dict[str, list[str]] = {}
    blocks = list(_blocks(page_md))
    by_block: dict[int, list[Unit]] = {}
    for u in units:
        by_block.setdefault(u.block_index, []).append(u)

    for idx, (bi, _off, block) in enumerate(blocks):
        lines = [l.strip() for l in block.split("\n") if l.strip()]
        cite_lines = [l for l in lines if _CITE_LINE.match(l)]
        non_cite = [l for l in lines if not _CITE_LINE.match(l)]
        if cite_lines and non_cite:
            # citation embedded in a content block: covers this block's units
            for u in by_block.get(bi, []):
                out.setdefault(u.uid, []).extend(cite_lines)
        elif cite_lines and not non_cite and idx > 0:
            prev_bi = blocks[idx - 1][0]
            for u in by_block.get(prev_bi, []):
                out.setdefault(u.uid, []).extend(cite_lines)
    # inline `Sources:` inside a unit's own text
    for u in units:
        if _CITE_LINE.search(u.text) or re.search(r"Sources?\s*:", u.text):
            m = re.search(r"(Sources?\s*:.*)$", u.text)
            if m:
                out.setdefault(u.uid, []).append(m.group(1))
    return out


def build_tree_index(worktree: str) -> tuple[dict, dict]:
    """basename -> [relative paths]; path -> line count. One pass, cached by
    callers. Excludes VCS internals."""
    idx: dict[str, list[str]] = {}
    counts: dict[str, int] = {}
    for root, dirs, files in os.walk(worktree):
        dirs[:] = [d for d in dirs if d != ".git"]
        for f in files:
            full = os.path.join(root, f)
            rel = os.path.relpath(full, worktree)
            idx.setdefault(f, []).append(rel)
            try:
                with open(full, "rb") as fh:
                    counts[rel] = fh.read().count(b"\n") + 1
            except OSError:
                pass
    return idx, counts


# ---------------------------------------------------------------------------
# Strata (§3) — mechanical, precedence-ordered, exhaustive over the
# eligible population. v3's design let an LLM annotate strata as "recorded
# labels"; a pattern classifier is strictly stronger on the review's own
# axis (a frozen enumeration that regeneration actually reproduces), so the
# LLM's pre-judging role is dropped entirely and recorded as a refinement.
# ---------------------------------------------------------------------------

STRATA = ("reverse_refs", "endpoints", "cross_module", "invariants",
          "flows", "other")

_S_REVREF = re.compile(
    r"\bused by\b|\bcallers?\b|\bcalled (?:from|by)\b|\binvoked by\b"
    r"|\bconsumed by\b|reverse reference|\breferences? (?:it|this)\b"
    r"|\bdepends? on\b|\bdependents?\b", re.I)
_S_ENDPOINT = re.compile(
    r"\b(?:GET|POST|PUT|DELETE|PATCH)\s+/|/api/|\bendpoints?\b|\bREST\b", re.I)
_S_INVARIANT = re.compile(
    r"\balways\b|\bnever\b|\bmust(?:\s+not)?\b|\bonly\b|\bevery time\b"
    r"|\bdefaults?\s+to\b|\bexactly\s+\d|\bat (?:most|least)\b"
    r"|\b\d+(?:\.\d+)?\s*(?:seconds?|minutes?|hours?|ms)\b", re.I)
_S_FLOW = re.compile(
    r"\bthen\b|\bstep\s+\d|\bsequence\b|\bafter (?:the|a|it)\b"
    r"|\bbefore (?:the|a|it)\b|\bfirst\b.*\bthen\b|\bworkflow\b|\bflow\b",
    re.I)


def classify_stratum(text: str, module_names: list[str]) -> str:
    """First match wins, so strata are mutually exclusive (§3). The
    `cross_module` test needs the corpus's module names: a unit naming two
    DIFFERENT modules asserts a cross-module relationship."""
    if _S_REVREF.search(text):
        return "reverse_refs"
    if _S_ENDPOINT.search(text):
        return "endpoints"
    low = text.lower()
    named = [m for m in module_names if m.lower() in low]
    if len(set(named)) >= 2 or re.search(r"cross-module|other modules?",
                                         text, re.I):
        return "cross_module"
    if _S_INVARIANT.search(text):
        return "invariants"
    if _S_FLOW.search(text):
        return "flows"
    return "other"


def enumerate_population(wiki_dir: str, worktree: str) -> dict[str, Any]:
    """Build the frozen enumeration over the numbered content pages (§1-§4).

    Returns {"units": [...], "strata_counts": {...}, "module_names": [...]}
    where each unit record carries uid, kind, text, stratum, eligibility,
    citation scoping and resolution status — everything sampling and
    bundling need, computed once.
    """
    import glob as _glob
    import json as _json

    module_names = sorted(
        os.path.basename(d)
        for d in _glob.glob(os.path.join(wiki_dir, "modules", "*"))
        if os.path.isdir(d) and os.path.basename(d) != "prelude-faq")
    tree_index, line_counts = build_tree_index(worktree)

    records: list[dict] = []
    for f in sorted(_glob.glob(os.path.join(wiki_dir, "modules", "*",
                                            "pages", "page-*.md"))):
        module = os.path.basename(os.path.dirname(os.path.dirname(f)))
        if module == "prelude-faq":
            continue
        page = f"{module}/{os.path.basename(f)[:-3]}"
        body = open(f, encoding="utf-8", errors="replace").read()
        header = []
        m = re.search(r"<details>.*?</details>", body, re.S)
        if m:
            header = [l.strip().lstrip("- ").strip("`")
                      for l in m.group(0).split("\n")
                      if l.strip().startswith("- ")]
        units = split_units(page, body)
        scoped = scope_citations(body, units)
        for u in units:
            if not is_eligible(u.text):
                continue
            cites = []
            status = "uncited"
            if u.uid in scoped:
                all_resolved = True
                for line in scoped[u.uid]:
                    for c in parse_citation_line(line):
                        c = resolve_citation(c, header, tree_index,
                                             line_counts)
                        cites.append({"raw": c.raw, "name": c.name,
                                      "ranges": c.ranges,
                                      "path": c.resolved_path,
                                      "status": c.status})
                        if c.status != "resolved":
                            all_resolved = False
                status = ("judgeable" if cites and all_resolved
                          else "unresolvable" if cites else "uncited")
            records.append({
                "uid": u.uid, "page": page, "kind": u.kind, "text": u.text,
                "char_span": list(u.char_span),
                "stratum": classify_stratum(u.text, module_names),
                "identifier_anchored": has_identifier(u.text),
                "status": status, "citations": cites,
            })
    counts: dict[str, dict] = {}
    for r in records:
        s = counts.setdefault(r["stratum"], {"total": 0, "judgeable": 0})
        s["total"] += 1
        if r["status"] == "judgeable":
            s["judgeable"] += 1
    return {"units": records, "strata_counts": counts,
            "module_names": module_names}


def draw_sample(enum: dict[str, Any], per_stratum: int = 20,
                seed: int = 20260826) -> dict[str, Any]:
    """Seeded, stratified sample over the frozen enumeration (§3).

    Shortfall contributes everything and is recorded; no backfilling. The
    sampling fraction per stratum is recorded for the inverse-probability
    statistics.
    """
    import random
    by: dict[str, list] = {s: [] for s in STRATA}
    for r in enum["units"]:
        by[r["stratum"]].append(r)
    rng = random.Random(seed)
    sample: list[dict] = []
    meta: dict[str, dict] = {}
    for s in STRATA:
        pool = sorted(by[s], key=lambda r: r["uid"])
        rng.shuffle(pool)
        take = pool[:per_stratum]
        meta[s] = {"candidates": len(pool), "sampled": len(take),
                   "shortfall": max(0, per_stratum - len(pool)),
                   "sampling_fraction": (len(take) / len(pool))
                   if pool else 0.0}
        sample.extend(take)
    return {"seed": seed, "per_stratum": per_stratum,
            "strata": meta, "units": sample}


# ---------------------------------------------------------------------------
# Evidence bundles (§5) and verdict folding (§6)
# ---------------------------------------------------------------------------

BUNDLE_CAP_LINES = 700
PAD = 20
HEADLESS_LINES = 120


def build_bundle(unit: dict, worktree: str) -> dict[str, Any]:
    """0-hop bundle for a judgeable unit: cited ranges padded ±20; a
    range-less citation contributes the file head AND records truncation
    whenever the file is longer (§5 — head-only evidence is the §6
    truncation case). Global cap 700 lines: cited ranges survive first in
    citation order, padding trimmed next, whole later citations dropped
    last, everything recorded."""
    pieces = []
    truncated = False
    for c in unit["citations"]:
        if c["status"] != "resolved":
            continue
        path = os.path.join(worktree, c["path"])
        try:
            lines = open(path, encoding="utf-8",
                         errors="replace").read().split("\n")
        except OSError:
            truncated = True
            continue
        n = len(lines)
        if c["ranges"]:
            for a, b in c["ranges"]:
                lo, hi = max(1, a - PAD), min(n, b + PAD)
                pieces.append({"path": c["path"], "cited": [a, b],
                               "span": [lo, hi],
                               "text": "\n".join(lines[lo - 1:hi])})
        else:
            hi = min(n, HEADLESS_LINES)
            if n > HEADLESS_LINES:
                truncated = True
            pieces.append({"path": c["path"], "cited": None,
                           "span": [1, hi], "headless": True,
                           "text": "\n".join(lines[:hi])})
    total = sum(p["span"][1] - p["span"][0] + 1 for p in pieces)
    dropped = 0
    while total > BUNDLE_CAP_LINES and pieces:
        # trim padding from the last piece first, then drop it whole
        p = pieces[-1]
        if p.get("cited") and p["span"] != [p["cited"][0], p["cited"][1]]:
            a, b = p["cited"]
            p["text"] = "\n".join(
                p["text"].split("\n")[p["span"][0] - a if a >= p["span"][0]
                                      else 0:])
            p["span"] = [a, min(b, a + BUNDLE_CAP_LINES)]
            truncated = truncated or (b - a + 1) > BUNDLE_CAP_LINES
        else:
            pieces.pop()
            dropped += 1
            truncated = True
        total = sum(q["span"][1] - q["span"][0] + 1 for q in pieces)
    return {"pieces": pieces, "lines": total,
            "truncated": truncated, "dropped_citations": dropped}


AUDIT_PROMPT = """You are auditing ONE claim from a generated wiki against source evidence. Output ONLY a JSON object.

## Claim (from page {page})
{claim}

## Evidence (from the exact source revision the wiki was generated from)
{evidence}

Return five INDEPENDENT binary checks, each true/false:
- "name": every code identifier the claim names exists in the evidence.{name_na}
- "context": the evidence is actually about the claim's subject (not a look-alike).
- "coverage": the evidence contains material that ADDRESSES the asserted behaviour or shape — not merely the named identifier.
- "type_shape": kinds/signatures/cardinalities asserted by the claim match the evidence.
- "functionality": the behaviour the claim asserts is what the evidence shows.

Judge ONLY against the evidence given. JSON shape:
{{"name": true, "context": true, "coverage": true, "type_shape": true, "functionality": true}}"""


def fold_verdict(binaries: dict, identifier_anchored: bool,
                 truncated: bool) -> str:
    """The §6 table. `binaries` holds majority-folded booleans; N may be
    None for identifier-free units (recorded n/a, never defaulted)."""
    n = binaries.get("name")
    c = binaries.get("context")
    v = binaries.get("coverage")
    t = binaries.get("type_shape")
    f = binaries.get("functionality")
    if identifier_anchored and n is False:
        return "contradicted" if not truncated else "unverifiable_name"
    if c is False:
        return "unverifiable_context"
    if v is False:
        return "unverifiable_coverage"
    if (t is False) or (f is False):
        return "unverifiable_truncated" if truncated else "contradicted"
    return "supported"


# ---------------------------------------------------------------------------
# Statistics (§3, §7): Wilson CIs, weighted overall, exposure-normalised
# hot-spots via inverse-probability weighting.
# ---------------------------------------------------------------------------

def wilson_ci(k: int, n: int, z: float = 1.6449) -> tuple:
    """Two-sided 90% Wilson interval (z=1.6449)."""
    if n == 0:
        return (0.0, 0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return (round(p, 4), round(max(0.0, centre - half), 4),
            round(min(1.0, centre + half), 4))


def fold_all(judgment_dir: str, arm: str = "0hop",
             min_repeats: int = 3) -> dict[str, dict]:
    """uid -> {verdict, binaries, stratum, page, repeats}. A unit short of
    `min_repeats` folds to verdict `incomplete` — never decided (exp/2's
    coverage lesson)."""
    import glob as _glob
    import json as _json
    from collections import defaultdict
    by: dict[str, list] = defaultdict(list)
    for p in _glob.glob(os.path.join(judgment_dir, f"*.{arm}.r*.json")):
        with open(p) as f:
            by_j = _json.load(f)
        by[by_j["unit"]["uid"]].append(by_j)
    out: dict[str, dict] = {}
    for uid, js in by.items():
        u = js[0]["unit"]
        if len(js) < min_repeats:
            out[uid] = {"verdict": "incomplete", "stratum": u["stratum"],
                        "page": u["page"], "repeats": len(js)}
            continue
        maj: dict[str, Any] = {}
        for k in ("name", "context", "coverage", "type_shape",
                  "functionality"):
            vals = [j["binaries"].get(k) for j in js]
            real = [v for v in vals if v is not None]
            maj[k] = ((sum(1 for v in real if v) > len(real) / 2)
                      if real else None)
        trunc = any(j["bundle"]["truncated"] for j in js)
        out[uid] = {"verdict": fold_verdict(maj, u["identifier_anchored"],
                                            trunc),
                    "binaries": maj, "stratum": u["stratum"],
                    "page": u["page"], "repeats": len(js),
                    "truncated": trunc}
    return out


def audit_report(enumeration: dict, stage2: dict,
                 folded: dict[str, dict]) -> dict[str, Any]:
    """§7 outputs 1 and 3 (machine side): per-stratum verdict rates with
    Wilson CIs over the judged sample, the status distribution over the
    frozen enumeration, and IPW page hot-spots."""
    from collections import Counter, defaultdict
    strata_counts = enumeration["strata_counts"]

    status_rates = {}
    for s, c in strata_counts.items():
        # status distribution comes from the FULL enumeration — it is a
        # census, not a sample, so no CI is needed.
        total = c["total"]
        judgeable = c["judgeable"]
        status_rates[s] = {"total": total, "judgeable": judgeable,
                           "judgeable_rate": round(judgeable / total, 4)
                           if total else 0.0}

    per_stratum: dict[str, dict] = {}
    verdict_names = ("supported", "contradicted", "unverifiable_name",
                     "unverifiable_context", "unverifiable_coverage",
                     "unverifiable_truncated", "incomplete")
    for s, meta in stage2["strata"].items():
        vs = [f for f in folded.values() if f["stratum"] == s]
        n = len(vs)
        counts = Counter(f["verdict"] for f in vs)
        per_stratum[s] = {"judged": n,
                          "sampling_fraction": meta["sampling_fraction"],
                          "candidates": meta["candidates"]}
        for v in verdict_names:
            k = counts.get(v, 0)
            per_stratum[s][v] = {"count": k, "ci": wilson_ci(k, n)}

    # Weighted overall contradicted rate over the JUDGEABLE population:
    # weight = the stratum's judgeable candidate count.
    num = den = 0.0
    for s, meta in stage2["strata"].items():
        vs = [f for f in folded.values() if f["stratum"] == s]
        if not vs:
            continue
        w = meta["candidates"]
        num += w * sum(1 for f in vs if f["verdict"] == "contradicted") / len(vs)
        den += w
    overall_contradicted = round(num / den, 4) if den else None

    # IPW hot-spots: sum of 1/fraction per contradicted unit, over the
    # page's candidate count in the enumeration.
    page_candidates: dict[str, int] = defaultdict(int)
    for r in enumeration["units"]:
        if r["status"] == "judgeable":
            page_candidates[r["page"]] += 1
    frac = {s: m["sampling_fraction"] for s, m in stage2["strata"].items()}
    page_hat: dict[str, float] = defaultdict(float)
    for f in folded.values():
        if f["verdict"] == "contradicted" and frac.get(f["stratum"]):
            page_hat[f["page"]] += 1.0 / frac[f["stratum"]]
    hot = [{"page": p, "est_contradicted_rate":
            round(page_hat[p] / page_candidates[p], 4),
            "judgeable_candidates": page_candidates[p]}
           for p in page_hat if page_candidates[p] >= 5]
    hot.sort(key=lambda x: -x["est_contradicted_rate"])

    return {"status_by_stratum": status_rates,
            "verdicts_by_stratum": per_stratum,
            "weighted_overall_contradicted": overall_contradicted,
            "hot_pages": hot[:15]}


# ---------------------------------------------------------------------------
# Sub-experiment arms (§5 question 2): file-level import graph + equal-token
# control. analyze_callgraph is package-level and unusable here.
# ---------------------------------------------------------------------------

_IMPORT = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)\s*;", re.M)
NEIGHBOUR_FILES = 3
NEIGHBOUR_LINES = 120


def build_import_graph(worktree: str) -> dict[str, Any]:
    """Mechanical Java/Kotlin file-level import graph over the pinned tree.

    Returns {"class_to_file": {fqcn: rel_path}, "imports": {rel_path:
    [fqcn,...]}}. Deterministic: files walked in sorted order; a duplicate
    FQCN (same class declared twice) keeps the lexicographically first path
    and records the collision.
    """
    class_to_file: dict[str, str] = {}
    imports: dict[str, list] = {}
    collisions: list = []
    for root, dirs, files in os.walk(worktree):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for f in sorted(files):
            if not (f.endswith(".java") or f.endswith(".kt")):
                continue
            rel = os.path.relpath(os.path.join(root, f), worktree)
            try:
                text = open(os.path.join(root, f), encoding="utf-8",
                            errors="replace").read()
            except OSError:
                continue
            pm = re.search(r"^\s*package\s+([\w.]+)\s*;", text, re.M)
            if pm:
                fqcn = f"{pm.group(1)}.{os.path.splitext(f)[0]}"
                if fqcn in class_to_file:
                    collisions.append(fqcn)
                else:
                    class_to_file[fqcn] = rel
            imports[rel] = _IMPORT.findall(text)
    return {"class_to_file": class_to_file, "imports": imports,
            "collisions": sorted(set(collisions))}


def import_neighbours(path: str, graph: dict,
                      cap: int = NEIGHBOUR_FILES) -> list[str]:
    """Files the cited file imports plus files importing it, deterministic
    order: shared-import count descending, then path."""
    c2f = graph["class_to_file"]
    imp = graph["imports"]
    mine = set(imp.get(path, []))
    out_files = {c2f[f] for f in mine if f in c2f}
    in_files = {p for p, fq in imp.items()
                if any(c2f.get(f) == path for f in fq)}
    cands = (out_files | in_files) - {path}

    def weight(p):
        return len(mine & set(imp.get(p, [])))
    ranked = sorted(cands, key=lambda p: (-weight(p), p))
    return ranked[:cap]


def build_arm_bundle(unit: dict, worktree: str, arm: str,
                     graph: Optional[dict] = None,
                     seed: int = 20260826) -> dict[str, Any]:
    """0hop / 1hop_imports / control bundles (§5).

    1hop adds up to 3 neighbour-file heads (120 lines each) to the 0-hop
    bundle. control adds the SAME budget filled with seeded-random
    same-module files — without it, "1-hop helps" is indistinguishable
    from "more context helps". The random pool excludes the cited files
    and the 1-hop neighbours so the control is genuinely topology-free.
    """
    base = build_bundle(unit, worktree)
    if arm == "0hop":
        return base
    cited = [c["path"] for c in unit["citations"]
             if c["status"] == "resolved"]
    if not cited:
        return base
    if graph is None:
        raise ValueError("1hop/control need the import graph")
    neigh: list[str] = []
    seen = set()
    for p in cited:
        for n in import_neighbours(p, graph):
            if n not in seen and n not in cited:
                seen.add(n)
                neigh.append(n)
    neigh = neigh[:NEIGHBOUR_FILES]

    if arm == "1hop_imports":
        extra = neigh
    elif arm == "control":
        import random as _random
        module_dir = os.path.dirname(cited[0])
        pool = sorted(p for p in graph["imports"]
                      if p.startswith(module_dir.split("/")[0])
                      and p not in cited and p not in neigh)
        rng = _random.Random(f"{seed}:{unit['uid']}")
        rng.shuffle(pool)
        # EQUAL token budget means equal to what 1-hop actually added: when
        # the graph found no neighbours, the control adds nothing either —
        # otherwise the "control" carries more context than the arm it
        # controls for, inverting the confound it exists to remove.
        extra = pool[:len(neigh)]
    else:
        raise ValueError(f"unknown arm {arm!r}")

    for p in extra:
        try:
            lines = open(os.path.join(worktree, p), encoding="utf-8",
                         errors="replace").read().split("\n")
        except OSError:
            continue
        hi = min(len(lines), NEIGHBOUR_LINES)
        base["pieces"].append({"path": p, "cited": None,
                               "span": [1, hi], "neighbour": arm,
                               "text": "\n".join(lines[:hi])})
    base["lines"] = sum(p["span"][1] - p["span"][0] + 1
                        for p in base["pieces"])
    base["arm"] = arm
    base["neighbour_files"] = extra
    return base

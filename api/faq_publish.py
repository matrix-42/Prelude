"""FAQ page generation, the deterministic citation gate, staged publication,
artifact rendering and the step-0 reconcile — the artifact half of
FAQ_MAINTENANCE.

Contract: docs/FAQ_DESIGN.md §3.5 (artifact layout under modules/prelude-faq/),
§6 (steps 0, 6, 7 — reconcile, staged publication protocol, render), §7.2-7.3
(page prompt + the citation gate that IS the publish gate).

Key invariants:
- faq.db is the source of truth; everything under modules/prelude-faq/ is
  derived and reconciled to it at run start (crash-recovery protocol).
- The final page file is NEVER overwritten before the faq.db transaction
  commits: new content goes to `<slug>.md.staged`, the DB txn records its
  sha256, then os.replace promotes it (r3 #1 / r4 verdict CLOSED).
- UNANSWERABLE is not a self-report: the gate re-parses every file:line
  citation and validates it against the recorded commit blob (r2 #7).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from api import wiki_prompts
from api.faq_store import utc_now, utc_now_iso, FaqConfig, FAQStore
from api.git_log import read_file_at_commit, resolve_basenames_at_commit
from api.job_model import now_aware
from api.jobs.stale_update import _shrink_guard
from api.wiki_llm import call_llm

logger = logging.getLogger(__name__)

FAQ_MODULE = "prelude-faq"
_FAQ_DIR = ("modules", FAQ_MODULE)
_DERIVED_STEMS = {"index", "rankings"}   # artifact pages with no cluster

# Citation extraction is TOKEN-based (S4R #2): the previous substring regex
# both truncated forbidden prefixes into "valid" citations (C:\src\foo.py:12 →
# foo.py:12; https://x.test/src/foo.py:12 → test/src/foo.py:12) and flagged
# prose like "version 1.2:3". Tokens are split on whitespace/brackets/quotes,
# then classified whole:
#   - contains :// or ? or = or # → URL/query → IGNORED (not a citation)
#   - contains a backslash or a drive prefix and ends :digits → INVALID
#     (a malformed citation attempt must fail the page, not slip through)
#   - strict `relpath.ext:line[-end]` with an ALPHABETIC extension → validated
#     against the commit blob ("1.2:3" has a numeric extension → ignored)
_TOKEN_SPLIT_RE = re.compile(r"[\s`()\[\]{}<>,;\"']+")
_STRICT_CITATION_RE = re.compile(
    r"^((?:[A-Za-z0-9_\-.]+/)*[A-Za-z0-9_\-.]+\.[A-Za-z][A-Za-z0-9]{0,7})"
    r":(\d{1,6})(?:-(\d{1,6}))?$")
_LINEISH_TAIL_RE = re.compile(r":\d{1,6}(?:-\d{1,6})?$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")

_UNANSWERABLE_RE = re.compile(r"^\s*UNANSWERABLE\b", re.IGNORECASE)


def faq_pages_dir(storage_dir: str) -> str:
    return os.path.join(storage_dir, *_FAQ_DIR, "pages")


def faq_page_relpath(slug: str) -> str:
    return f"modules/{FAQ_MODULE}/pages/{slug}.md"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Pre-gate citation repair (user decision 2026-07-08): the model sometimes
# cites a bare filename (`Foo.java:12`) instead of the repo-relative path
# (`src/.../Foo.java:12`). The file is real; only the path is incomplete, and
# the consuming agent resolves it anyway — so repair it ONCE (bare → unique
# full path) before the gate, then let the page through. Ambiguous or absent
# basenames are left untouched (the gate then judges them).
# ---------------------------------------------------------------------------

def repair_bare_citations(md: str, repo_path: str, commit: str,
                          subfolder: str = "") -> Tuple[str, int]:
    """Rewrite bare-filename citations to their UNIQUE repo-relative path at
    `commit`. Returns (repaired_md, n_repaired). Only rewrites a bare name
    that (a) does not already resolve at the repo/subfolder root and (b) maps
    to exactly one file in the tree; everything else is left verbatim."""
    body = md or ""
    bare: set = set()
    for raw in _TOKEN_SPLIT_RE.split(body):
        token = raw.strip(".,:;!?*")
        if not token or not _LINEISH_TAIL_RE.search(token):
            continue
        if "://" in token or "?" in token or "=" in token or "#" in token:
            continue
        if ("\\" in token or "\x00" in token or _DRIVE_RE.match(token)
                or token.startswith("/")):
            continue
        m = _STRICT_CITATION_RE.match(token)
        if m is None:
            continue
        path = m.group(1)
        if "/" in path:
            continue                        # already has a directory
        rel = f"{subfolder}/{path}" if subfolder else path
        if read_file_at_commit(repo_path, commit, rel) is not None:
            continue                        # bare name already resolves
        if subfolder and read_file_at_commit(repo_path, commit, path) is not None:
            continue
        bare.add(path)
    if not bare:
        return body, 0
    resolved = resolve_basenames_at_commit(repo_path, commit, bare)
    n = 0
    for base, full in resolved.items():
        if full == base:
            continue
        # Replace `base` only in citation position: not preceded by a path/word
        # char, and immediately followed by `:<digit>`.
        pat = re.compile(r"(?<![\w/.])" + re.escape(base) + r"(?=:\d)")
        body, k = pat.subn(full, body)
        n += k
    return body, n


# ---------------------------------------------------------------------------
# §7.3 — the deterministic citation gate
# ---------------------------------------------------------------------------

@dataclass
class GateResult:
    ok: bool
    reason: str = ""
    valid: List[str] = field(default_factory=list)      # full path:line locators
    cited_paths: List[str] = field(default_factory=list)  # bare deduped paths
                                                        # (the flag channel — S4R #8)
    invalid: List[str] = field(default_factory=list)
    unanswerable: bool = False


def validate_citations(md: str, repo_path: str, commit: str,
                       subfolder: str = "", *,
                       min_chars: int = 80) -> GateResult:
    """The publish gate (§7.3). Deterministic, zero LLM:
    0. an UNANSWERABLE emission fails (by design — stays latent);
    1. every file:line[-range] citation is parsed;
    2. paths are validated by read_file_at_commit's repo-relative safety
       (absolute, `.`/`..`, drive letters → unreadable → invalid); backslashes
       and NUL are rejected here explicitly;
    3. content is read AT THE RECORDED COMMIT (`git show`), never the mutable
       working tree — dirty-only/untracked files do not exist in the blob and
       therefore fail (r2 #7); line ranges must be in-bounds;
    4. zero valid citations → fail (an uncited factual answer is not
       publishable); ANY invalid citation → fail (the page must prove itself);
    5. the FAQ floor is an empty/garbage guard only (min_chars ~80 — the user's
       explicit call: FAQ pages are intentionally short).
    """
    if _UNANSWERABLE_RE.match(md or ""):
        return GateResult(False, "unanswerable", unanswerable=True)
    body = (md or "").strip()
    if len(body) < min_chars:
        return GateResult(False, f"below floor ({len(body)} < {min_chars})")
    valid: List[str] = []
    cited_paths: List[str] = []
    invalid: List[str] = []
    seen: set = set()
    for raw in _TOKEN_SPLIT_RE.split(body):
        token = raw.strip(".,:;!?*")           # trailing prose punctuation
        if not token or not _LINEISH_TAIL_RE.search(token):
            continue                            # no :line tail → not a citation
        if "://" in token or "?" in token or "=" in token or "#" in token:
            continue                            # URL/query → ignored
        if token in seen:
            continue
        seen.add(token)
        if ("\\" in token or "\x00" in token or _DRIVE_RE.match(token)
                or token.startswith("/")):      # absolute unix path (HR #13)
            invalid.append(token)               # malformed citation attempt
            continue
        m = _STRICT_CITATION_RE.match(token)
        if m is None:
            continue                            # e.g. "1.2:3" → prose, ignored
        path, start_s, end_s = m.group(1), m.group(2), m.group(3)
        cite = f"{path}:{start_s}" + (f"-{end_s}" if end_s else "")
        rel = f"{subfolder}/{path}" if subfolder else path
        content = read_file_at_commit(repo_path, commit, rel)
        if content is None and subfolder:
            # Scoped wikis (HR #4): the generator works at the clone and may
            # naturally emit clone-root-relative paths; accept either base.
            content = read_file_at_commit(repo_path, commit, path)
        if content is None:
            invalid.append(cite)
            continue
        n_lines = content.count("\n") + 1
        start, end = int(start_s), int(end_s or start_s)
        if not (1 <= start <= end <= n_lines):
            invalid.append(cite)
            continue
        valid.append(cite)
        if path not in cited_paths:
            cited_paths.append(path)
    if invalid:
        return GateResult(False, f"invalid citations: {invalid[:5]}",
                          valid=valid, cited_paths=cited_paths, invalid=invalid)
    if not valid:
        return GateResult(False, "no file:line citations")
    return GateResult(True, "ok", valid=valid, cited_paths=cited_paths)


# ---------------------------------------------------------------------------
# §7.2 — page generation: SOURCE CODE ONLY (user hard requirement)
# ---------------------------------------------------------------------------
# FAQ answers are derived exclusively from the source tree. NO wiki page
# content is ever inlined into the prompt, and citations may only point at
# source files — generated artifacts must never feed on each other (circular
# reference / feedback-loop hazard the user explicitly forbade). The wiki-page
# hints collected from analytics remain merge-context metadata ONLY.

async def generate_faq_answer(*, provider: str, model: Optional[str],
                              canonical: str, variants: List[str],
                              repo_path: str, head_sha: str) -> str:
    """One claude -p call with the read-only tool set, cwd = the live clone
    (design O3: live HEAD, recorded as wiki_commit_at_write pre-generation).
    Input = the question ONLY; the model researches the source itself."""
    tmpl = wiki_prompts.load("faq_page")
    prompt = tmpl.format(
        canonical=canonical,
        variants="\n".join(f"- {v}" for v in variants[:10]) or "- (none)",
        head_sha=head_sha,
    )
    return await call_llm(provider=provider, model=model, prompt=prompt,
                          cwd=repo_path, effort="medium")


# ---------------------------------------------------------------------------
# §6 step 6 — staged publication protocol
# ---------------------------------------------------------------------------

def write_staged(storage_dir: str, slug: str, content: str) -> str:
    """Step 1 of the protocol: write `<slug>.md.staged` atomically; the FINAL
    file is not touched. Returns the staged content's sha256 (the DB key)."""
    pages = faq_pages_dir(storage_dir)
    os.makedirs(pages, exist_ok=True)
    staged = os.path.join(pages, f"{slug}.md.staged")
    tmp = staged + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, staged)
    return _sha256(content)


def promote_staged(storage_dir: str, slug: str) -> None:
    """Step 3: os.replace(staged → final). Crash before this is repaired by
    reconcile (DB hash == staged hash → complete the replace)."""
    pages = faq_pages_dir(storage_dir)
    os.replace(os.path.join(pages, f"{slug}.md.staged"),
               os.path.join(pages, f"{slug}.md"))


def _strip_faq_preamble(md: str) -> str:
    """Deterministically drop any LLM narration before the first `# ` heading
    (the skeleton REQUIRES the page to start with it; observed leak: "Now I
    have everything verified to write the FAQ answer."). If no heading exists
    in the first 15 lines, leave content untouched (the gate already vetted
    it)."""
    lines = (md or "").splitlines()
    for i, ln in enumerate(lines[:15]):
        if ln.startswith("# "):
            return "\n".join(lines[i:]).strip() + "\n"
    return md


def _insert_before_footer(md: str, block: str) -> str:
    """Place a section before the trailing `> Verified...` footer when
    present, else append."""
    if not block:
        return md
    lines = md.rstrip().splitlines()
    for i in range(len(lines) - 1, max(len(lines) - 4, -1), -1):
        if lines[i].startswith("> Verified"):
            return "\n".join(lines[:i]).rstrip() + block + "\n" + \
                "\n".join(lines[i:]) + "\n"
    return md.rstrip() + block


def _norm_q(x: str) -> str:
    return re.sub(r"\s+", " ", (x or "").strip().lower())


_ARTICLE_RE = re.compile(r"\b(?:a|an|the)\b")
_PUNCT_RE = re.compile(r"[^\w\s]")


def _display_norm(x: str) -> str:
    """Near-duplicate folding key for DISPLAY surfaces (user rule: an added
    article or punctuation change must never count as a second phrasing).
    lowercase → strip punctuation → drop English articles → collapse ws.
    Safe because display fields are hard-guarded English-only. Fingerprint
    hashing (dedup/revival) deliberately stays on the looser _norm — this
    key only decides what readers see."""
    x = _PUNCT_RE.sub(" ", (x or "").lower())
    x = _ARTICLE_RE.sub(" ", x)
    return re.sub(r"\s+", " ", x).strip()


def _distinct_phrasings(canonical: str, rows: List[Dict[str, Any]],
                        cap: int) -> List[str]:
    """Fold variant rows into ≤cap genuinely distinct phrasings: group by
    _display_norm, SUM counts within a group (so 'the tax rate' ×5 + 'tax
    rate' ×4 outranks a phrasing asked 6×), representative = the group's
    most-asked raw text, canonical's own group excluded. True paraphrases
    are deliberately KEPT — they are the retrieval keys that make the
    index fast path match."""
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        q = (r.get("question") or "").strip()
        if not q:
            continue
        key = _display_norm(q)
        if not key:
            continue
        g = groups.setdefault(key, {"text": q, "text_count": 0, "total": 0})
        g["total"] += int(r.get("count") or 0)
        if int(r.get("count") or 0) > g["text_count"]:
            g["text"], g["text_count"] = q, int(r.get("count") or 0)
    groups.pop(_display_norm(canonical), None)
    ordered = sorted(groups.values(),
                     key=lambda g: (-g["total"], _display_norm(g["text"])))
    return [g["text"] for g in ordered[:cap]]


def _also_asked_block(canonical: str, variants: List[str]) -> str:
    """Deterministic variants section (user rule: the phrasings people
    actually used must appear on the page — injected by the orchestrator, not
    left to the LLM)."""
    _norm = _norm_q
    seen = {_norm(canonical)}
    uniq = []
    for v in variants:
        if v and _norm(v) not in seen:
            seen.add(_norm(v))
            uniq.append(v.strip())
    if not uniq:
        return ""
    return ("\n\n## Also asked\n\n"
            + "\n".join(f"- {v}" for v in uniq[:8]) + "\n")


def _replace_also_asked(md: str, block: str) -> str:
    """Deterministically swap the '## Also asked' section for `block` (which
    may be empty → section removed). Never touches any other content."""
    lines = (md or "").splitlines()
    out, i = [], 0
    while i < len(lines):
        if lines[i].strip() == "## Also asked":
            i += 1
            while i < len(lines) and not (lines[i].startswith("#")
                                          or lines[i].startswith("> Verified")):
                i += 1
            continue
        out.append(lines[i])
        i += 1
    base = "\n".join(out).rstrip() + "\n"
    return _insert_before_footer(base, block)


async def refresh_variant_blocks(fstore: FAQStore, repo_key: str,
                                 storage_dir: str, cfg: FaqConfig) -> int:
    """Step 6.5 — zero-LLM Also-asked refresh (user rule: a phrasing merged
    into a served cluster appears on its page at the NEXT nightly run, not
    only once min_new_variants_for_rewrite accumulates). variants_at_write is
    NOT touched here, so the LLM answer-rewrite trigger fires on schedule.

    Follows the staged protocol per page: staged write → update_page_hash
    (revalidates served in-txn; a concurrent demotion discards the staged
    file) → os.replace. Content-compared, so untouched pages are no-ops and
    pages regenerated earlier this run (already carrying the fresh block)
    are skipped naturally. Returns the number of pages refreshed."""
    pages_dir = faq_pages_dir(storage_dir)
    refreshed = 0
    for row in await fstore.list_clusters(repo_key):
        if row["status"] != "served":
            continue
        path = os.path.join(pages_dir, f"{row['slug']}.md")
        if not os.path.isfile(path):
            continue          # missing served pages are the regen path's job
        with open(path, encoding="utf-8") as f:
            current = f.read()
        rows = await fstore.variant_rows(row["id"])
        folded = _distinct_phrasings(row["canonical"], rows, 8)
        updated = _replace_also_asked(
            current, _also_asked_block(row["canonical"], folded))
        if updated == current:
            continue
        content_hash = write_staged(storage_dir, row["slug"], updated)
        if await fstore.update_page_hash(row["id"], content_hash):
            promote_staged(storage_dir, row["slug"])
            refreshed += 1
        else:
            try:
                os.remove(os.path.join(pages_dir, f"{row['slug']}.md.staged"))
            except FileNotFoundError:
                pass
    return refreshed


async def publish_page(fstore: FAQStore, *, storage_dir: str, cluster_row,
                       content: str, route: int, victim_id: Optional[str],
                       wiki_commit: str, cited_files: List[str],
                       cleared_reasons: List[str],
                       cleared_conflict_ids: List[int], cfg: FaqConfig,
                       variants: Optional[List[str]] = None) -> None:
    """The full §6 step-6 protocol for one page: staged write → ONE faq.db
    transaction (promote/refresh + victim demotion + tombstones + metadata,
    revalidated in-txn) → os.replace. The caller re-renders artifacts after
    (step 7 / render_artifacts). Raises PublicationConflict on a stale plan.

    `cited_files` = the gate-validated SOURCE files this answer cites — the
    refresh trigger channel (STALE_UPDATE intersects its changed-file list
    with these; wiki pages play no part, per the source-only rule)."""
    slug = cluster_row["slug"]
    content = _strip_faq_preamble(content)
    if variants:
        # Block content comes from the DB, folded (user anti-bloat rule):
        # near-duplicate phrasings (article/punctuation/case) collapse into
        # one entry; ≤8 genuinely distinct phrasings, most-asked first.
        rows = await fstore.variant_rows(cluster_row["id"])
        folded = _distinct_phrasings(cluster_row["canonical"], rows, 8)
        content = _insert_before_footer(content, _also_asked_block(
            cluster_row["canonical"], folded))
    content_hash = write_staged(storage_dir, slug, content)
    variants_count = await fstore.variant_count(cluster_row["id"])
    await fstore.commit_publication(
        cluster_row["id"], route=route, victim_id=victim_id,
        page_content_hash=content_hash, wiki_commit=wiki_commit,
        cited_files=sorted(set(cited_files)), variants_count=variants_count,
        answer_source="source", cleared_reasons=cleared_reasons,
        cleared_conflict_ids=cleared_conflict_ids, cfg=cfg, now=utc_now())
    promote_staged(storage_dir, slug)


# ---------------------------------------------------------------------------
# §6 step 7 — artifact rendering (zero LLM)
# ---------------------------------------------------------------------------

def _served_rows(fstore_rows) -> list:
    return [r for r in fstore_rows if r["status"] == "served"]


async def render_artifacts(fstore: FAQStore, repo_key: str, storage_dir: str,
                           cfg: FaqConfig) -> Dict[str, Any]:
    """Rebuild manifest.json + index.md + rankings.md from (DB ∩ disk), then
    write faq.revision (a hash of the FULL artifact set — r4 #7) into
    generation.yaml so the skill sync signature moves. Renders whenever the
    repo has ANY ranked cluster or ≥1 served page (r4 #2-crit); a repo with
    zero clusters gets no module at all."""
    from api.wiki_storage import update_generation_yaml_safe
    rows = await fstore.list_clusters(repo_key)
    active = [r for r in rows if r["status"] != "archived"]
    if not active:
        # Zero-cluster CLEANUP (S4R #5): remove the module and blank the
        # revision so skills drop the dead entries on their next sync.
        mod_dir = os.path.join(storage_dir, *_FAQ_DIR)
        had_dir = os.path.isdir(mod_dir)
        if had_dir:
            import shutil
            shutil.rmtree(mod_dir, ignore_errors=True)
        # Clear a stale revision even when the dir is already gone (HR #16),
        # so skill caches drop dead FAQ entries on their next sync.
        try:
            import yaml as _y
            gen_p = os.path.join(storage_dir, "generation.yaml")
            if os.path.isfile(gen_p):
                gen = _y.safe_load(open(gen_p)) or {}
                if (gen.get("faq") or {}).get("revision"):
                    update_generation_yaml_safe(storage_dir, updates={
                        "faq": {"revision": None, "served": 0,
                                "updated_at": utc_now_iso()}})
                    had_dir = True
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass
        return {"rendered": False,
                "reason": "no clusters (cleaned up)" if had_dir
                else "no clusters"}
    served = _served_rows(rows)
    pages_dir = faq_pages_dir(storage_dir)
    os.makedirs(pages_dir, exist_ok=True)

    # Served entries whose page file actually exists (DB ∩ disk).
    def _exists(r):
        return os.path.isfile(os.path.join(pages_dir, f"{r['slug']}.md"))
    on_disk = [r for r in served if _exists(r)]

    # Boards may only reference pages that EXIST on disk (codex intent C1):
    # a served row whose file vanished must not become a dead board link.
    _disk_ok = {r["id"] for r in on_disk}
    rows_for_boards = [r for r in rows
                       if r["status"] != "served" or r["id"] in _disk_ok]
    rankings_md = _render_rankings(rows_for_boards, cfg)
    # Alternate phrasings per served cluster for the index (≤3, folded:
    # near-duplicates collapse, canonical excluded) — a variant-only
    # phrasing must be findable index-first.
    variants_map: Dict[str, List[str]] = {}
    for r in on_disk:
        alts = _distinct_phrasings(
            r["canonical"], await fstore.variant_rows(r["id"]), 3)
        if alts:
            variants_map[r["id"]] = alts
    index_md = _render_index(on_disk, variants_map)
    # Last-moment existence recheck (S4R #4): a purge racing this render must
    # not leave manifest entries for vanished pages. (The per-wiki flock in
    # the maintenance job is the primary serialization; this is the belt.)
    on_disk = [r for r in on_disk if _exists(r)]
    index_md = _render_index(on_disk, variants_map)
    manifest = {
        "wiki_structure": {
            "id": FAQ_MODULE,
            "title": "FAQ",
            # index first (sorts to the skill's entry point), then rankings,
            # then served pages by freshness. NO filePaths on any entry —
            # FAQ pages must never look source-bearing to stale-update.
            "pages": ([{"id": "index", "title": "FAQ Index"},
                       {"id": "rankings", "title": "FAQ Rankings"}]
                      + [{"id": r["slug"], "title": r["canonical"]}
                         for r in on_disk]),
        },
        "faq_module": True,
    }
    _atomic_write(os.path.join(pages_dir, "rankings.md"), rankings_md)
    _atomic_write(os.path.join(pages_dir, "index.md"), index_md)
    _atomic_write(os.path.join(storage_dir, *_FAQ_DIR, "manifest.json"),
                  json.dumps(manifest, ensure_ascii=False, indent=1))

    # faq.revision covers the full artifact set: index + rankings + pages.
    h = hashlib.sha256()
    h.update(index_md.encode()); h.update(rankings_md.encode())
    for r in on_disk:
        h.update((r["page_content_hash"] or "").encode())
    revision = h.hexdigest()[:16]
    update_generation_yaml_safe(storage_dir, updates={
        "faq": {"revision": revision,
                "updated_at": utc_now_iso(),
                "served": len(on_disk)}})
    await fstore.set_rerender_needed(repo_key, False)
    return {"rendered": True, "revision": revision, "served": len(on_disk)}


def _render_index(served_on_disk: list,
                  variants_map: Optional[Dict[str, List[str]]] = None) -> str:
    """The skill's entry point. Each row carries the canonical question AND
    up to 3 alternate phrasings (user gap report: a later-merged variant that
    shares no keywords with the canonical was unfindable index-first — the
    variants lived only on the page body)."""
    lines = [
        "# FAQ Index",
        "",
        "Questions agents actually asked about this repository, with verified",
        "source-`file:line`-cited answers. **Read this index first**; match",
        "the user's question against BOTH the Question and the Also-asked",
        "columns, open the matching FAQ page, then verify its cited SOURCE",
        "FILES directly. Hot-question boards: [FAQ Rankings](./rankings.md).",
        "",
        "| Question | Also asked | Page |",
        "|---|---|---|",
    ]
    for r in served_on_disk:
        q = r["canonical"].replace("|", "\\|")
        alts = " · ".join(
            a[:90].replace("|", "\\|")
            for a in (variants_map or {}).get(r["id"], []))
        lines.append(f"| {q} | {alts} | [{r['slug']}](./{r['slug']}.md) |")
    if not served_on_disk:
        lines.append("| _No FAQ pages published yet — see the rankings for "
                     "what is being asked._ | | — |")
    return "\n".join(lines) + "\n"


def _render_rankings(rows: list, cfg: FaqConfig) -> str:
    """7/30/100-day boards over SERVED clusters only (user amendment: a board
    full of unclickable 'no page yet' rows is useless to readers). Latent
    demand is surfaced separately in one clearly-labeled 'awaiting answers'
    tail section — so the page is never empty while there is usage, but every
    board row is a clickable answer."""
    from api.faq_intake import _matches_ignored
    include_latent = cfg.ranking_include_latent
    visible = [r for r in rows
               if not _matches_ignored(r["canonical"], cfg.ignored_patterns)]
    served = [r for r in visible if r["status"] == "served"]
    latent = [r for r in visible if r["status"] == "latent"] \
        if include_latent else []
    out = ["# FAQ Rankings", "",
           "The most-asked questions with PUBLISHED answers, per rolling",
           "window. Questions still awaiting an answer are listed at the",
           "bottom.", ""]
    windows = [("Last 7 days", "score_7d", cfg.ranking_windows["7d"]["limit"]),
               ("Last 30 days", "score_30d", cfg.ranking_windows["30d"]["limit"]),
               ("Last 100 days", "score_100d", cfg.ranking_windows["100d"]["limit"])]
    for title, col, limit in windows:
        ranked = sorted((r for r in served if (r[col] or 0) > 0),
                        key=lambda r: (-(r[col] or 0), r["id"]))[:limit]
        out += [f"## {title}", ""]
        if not ranked:
            out += ["_No published FAQs in this window yet._", ""]
            continue
        # U16 (codex review): the question itself is the link — a raw slug
        # column wrapped badly in the reader and added no information.
        out += ["| # | Question | Score |", "|---|---|---:|"]
        for i, r in enumerate(ranked, 1):
            q = r["canonical"].replace("|", "\\|")
            out.append(f"| {i} | [{q}](./{r['slug']}.md) | {round(r[col], 1)} |")
        out.append("")
    hot_latent = sorted((r for r in latent if (r["score_7d"] or 0) > 0
                         or (r["score_30d"] or 0) > 0),
                        key=lambda r: (-(r["score_30d"] or 0), r["id"]))[:10]
    if hot_latent:
        out += ["## Hot questions awaiting answers", "",
                "Frequently asked, not yet published (answers are generated "
                "nightly when they qualify):", ""]
        for r in hot_latent:
            out.append(f"- {r['canonical']}")
        out.append("")
    return "\n".join(out) + "\n"

def _atomic_write(path: str, content: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# §6 step 0 — RECONCILE (crash recovery; faq.db is truth)
# ---------------------------------------------------------------------------

async def reconcile_artifacts(fstore: FAQStore, repo_key: str,
                              storage_dir: str,
                              cfg: FaqConfig) -> Dict[str, Any]:
    """Repair every crash window + force_rebuild purge before the pipeline
    runs. Returns {"missing_served": [cluster ids needing top-priority regen],
    "repaired": {...}} — missing pages defeat the idle LLM-skip (r4 #6)."""
    stats = {"staged_completed": 0, "staged_discarded": 0, "orphans_removed": 0,
             "tombstones_deleted": 0}
    pages_dir = faq_pages_dir(storage_dir)
    rows = await fstore.list_clusters(repo_key)
    served = {r["slug"]: r for r in _served_rows(rows)}
    now_iso = utc_now_iso()

    if os.path.isdir(pages_dir):
        # 1. staged files first (r3 #1): complete or discard by hash.
        for fn in sorted(os.listdir(pages_dir)):
            if not fn.endswith(".md.staged"):
                continue
            slug = fn[:-len(".md.staged")]
            spath = os.path.join(pages_dir, fn)
            try:
                with open(spath, encoding="utf-8") as f:
                    shash = _sha256(f.read())
            except OSError:
                continue
            row = served.get(slug)
            if row is not None and row["page_content_hash"] == shash:
                promote_staged(storage_dir, slug)      # DB committed → finish
                stats["staged_completed"] += 1
            else:
                os.unlink(spath)                       # crash before DB txn
                stats["staged_discarded"] += 1
        # 2. orphan pages: on disk but not served — EXCEPT derived artifacts
        #    and live tombstones (r4 #1).
        live_ts = await fstore.live_tombstone_paths(repo_key)
        for fn in sorted(os.listdir(pages_dir)):
            if not fn.endswith(".md"):
                continue
            stem = fn[:-3]
            if stem in _DERIVED_STEMS or stem in served:
                continue
            rel = faq_page_relpath(stem)
            if rel in live_ts:
                continue                               # tombstone owns it
            os.unlink(os.path.join(pages_dir, fn))
            stats["orphans_removed"] += 1
    # 3. due tombstones: delete their pages + rows.
    for ts in await fstore.due_tombstones(repo_key):
        p = os.path.join(storage_dir, ts["page_path"])
        try:
            if os.path.isfile(p):
                os.unlink(p)
        except OSError:
            pass
        await fstore.remove_tombstone(repo_key, ts["page_path"])
        stats["tombstones_deleted"] += 1
    # 4. served clusters whose page file is missing → top regen priority.
    missing_served = [r["id"] for slug, r in served.items()
                      if not os.path.isfile(os.path.join(pages_dir,
                                                         f"{slug}.md"))]
    return {"missing_served": missing_served, "repaired": stats}

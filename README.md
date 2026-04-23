# Prelude

**Turn a large codebase into a wiki your AI can trust.**

Prelude reads a source-code repository and emits a richly cross-referenced developer wiki — architecture diagrams, data models, business flows, reverse references, aggregation patterns — using an agentic multi-round LLM pipeline. The output is Markdown on disk, designed to be served to other AI agents (e.g. Claude Code sessions) as authoritative context that prevents hallucinated answers on non-trivial codebases.

- Organises a repo by business domain, not by architectural pattern
- Documents cross-module relationships and transitive reference chains that single-shot LLM runs miss
- Generates validated per-page Mermaid diagrams + `Sources: [file:line]()` citations
- Runs as a weekly batch job; resumes cleanly from the last successful page
- Supports per-repo **guidance** files that steer structure + content
- LLM dispatch is **claude-code-subscription only** — Prelude shells out to `claude -p` so the host's Claude subscription handles inference; no API key needed

---

## Quick start

```bash
# One-time setup
cd api && uv sync && cd ..
npm ci --legacy-peer-deps

# Start backend + frontend
./start.sh
```

- UI: `http://localhost:3000`
- API: `http://localhost:8001`
- Cache: `~/.prelude/wikicache/`

### Configuration (optional)

Drop a `.env.local` at the repo root to override port defaults:

```bash
PORT=8002             # FastAPI backend port (default 8001)
FRONT_PORT=3000       # Next.js dev port (default 3000)
```

`start.sh` sources `.env` then `.env.local`; `NEXT_PUBLIC_BACKEND_PORT` is auto-derived from `PORT` so the browser bundle reaches the right backend on a same-host deploy.

### Requirements

- Node.js 20+
- Python 3.11+ (managed with `uv`)
- Claude Code CLI (`claude`) installed and authenticated — Prelude shells out to `claude -p` for every LLM call. Authenticate once with `claude /login` (OAuth via Anthropic subscription); the token is read from the macOS keychain or `CLAUDE_CODE_OAUTH_TOKEN` env var.

---

## Generating a wiki

### From the UI

Enter a local repo path on the home page and hit generate.

### From the API

```bash
curl -X POST http://localhost:8001/api/wiki/generate \
  -H "Content-Type: application/json" \
  -d '{
    "owner": "local",
    "repo": "my-app",
    "repo_type": "local",
    "local_path": "/absolute/path/to/repo",
    "provider": "claude-code-subscription",
    "model": "sonnet",
    "language": "en",
    "tier": "large"
  }'
```

`tier` selects the generation pipeline:

| Tier | Pages | Cost | Best for |
|---|---|---|---|
| `large` | 15–30 (4 cross-cutting synth + N per-topic) | high | 300+ source files; full WebService-style wiki |
| `medium` | 5–10 content pages | mid | 30–300 files; concise structure pipeline |
| `small` | 1–2 content pages | low | 5–30 files; one or two focused pages |

Poll status with `GET /api/wiki/status/<job_id>`. A `large`-tier run on a ~2 000-file Java codebase produces ~30 pages in 3–5 hours. If Claude rate-limits, just re-POST the same body — completed pages on disk are skipped.

---

## Per-repo guidance

Per-repo guidance lives at `~/.prelude/guidance/<repo_type>__<owner>__<repo>.md` (Prelude-managed; not in the target repo). It steers the structure (top-level sections, page breakdowns) and seeds the LLM with architectural facts that aren't obvious from source alone. The file is appended to every LLM prompt during generation.

Typical guidance content:
- **Structural hints** — "Group X and Y as a single index section with these child pages."
- **Architectural facts** — "Indirect aggregation chain A → B → C that AI wikis consistently miss."
- **Skip-lists** — "Internal utility packages do not deserve their own page."
- **Framing rules** — "This guidance overrides framing and emphasis, not facts. Verify with Grep before citing."

The UI has a **Repository Guidance** button on the repo page that opens a modal with diff indicator, reset-to-file, and save-to-disk buttons. Size cap: 32 KB.

> **Multi-module note:** the `feat/multi-module` branch reshapes guidance into a single per-repo `guidance.md` co-located with the wiki cache (`~/.prelude/wikicache/<key>/guidance.md`) and uses an LLM scoping pass to attribute sections to specific modules. See `docs/MULTI_MODULE_DESIGN.md`.

---

## Design invariants

- **Source code wins over everything.** Guidance shapes framing; LLM tool-use supplements; but if any layer contradicts the source file under a page, the source is the ground truth.
- **The LLM emits content as text.** The `claude -p` subprocess runs with tools limited to `Read / Grep / Glob` — no Write or Edit. Pages are saved by the orchestrator, not by the LLM.
- **Everything is regenerable.** The wiki is a pure function of (source tree, guidance). Delete the cache directory and regenerate.

---

# Architecture

The rest of this document describes how a wiki is produced end-to-end and the design choices behind each phase — written for contributors, not end users of a generated wiki.

## 1. What the system does

A Prelude job turns a Git repository (local path today; GitHub/GitLab/BitBucket planned) into an AI-authored technical wiki. The wiki is a directory of Markdown pages cross-linked to each other, with a machine-readable `manifest.json` index, saved to `~/.prelude/wikicache/…`. The output is designed to be:

1. **Ground-truth context for AI coding assistants.** Another Claude Code (or similar) session can read the wiki as authoritative context and give accurate, non-hallucinated answers about the codebase.
2. **Human-readable.** Every page has architecture diagrams, business flows, dependency tables, and cross-module references — usable as onboarding documentation.
3. **Regenerable.** The full wiki is a function of the source tree + a small `.prelude/guidance.md` hint file. A weekly batch job re-derives the wiki from scratch.

The fork is tuned for **large internal Java codebases** (~2 000–3 000 files, 60–80 top-level packages) and has been validated on a large internal codebase. It produces a 30-page, 600–700 KB Markdown corpus in 3–5 hours on the Claude-Code-subscription provider.

## 2. End-to-end pipeline

```mermaid
graph TD
    A[POST /api/wiki/generate] --> B[Phase 1: Fetch & analyze repo]
    B --> D[Phase 3: Determine wiki structure<br/>1 LLM call]
    D --> E[Phase 4: Generate pages<br/>4 LLM calls per page × N pages]
    E --> F[Phase 5: Cross-reference synthesis<br/>4 LLM calls]
    F --> G[Phase 6: Revision pass<br/>2 LLM calls per page]
    G --> H[Postprocess: INDEX.md + cross-link backfill]
    H --> I[Wiki on disk<br/>~/.prelude/wikicache/...]

    style D fill:#e1f5fe
    style E fill:#fff9c4
    style F fill:#e1f5fe
    style G fill:#e1f5fe
```

Phase 1 is pure static analysis. Phases 3–6 invoke the LLM. Each LLM call is a separate `claude -p` subprocess — no conversation state is shared across calls; the full prompt is resent every time.

(Phase 2, an embedding/RAG retrieval step, was removed when the project locked to `claude-code-subscription` — the LLM's own Read/Grep/Glob tools subsume any benefit RAG offered. Phase numbering preserves history so logs and prompt comments stay legible.)

### Phase 1 — Fetch & analyze repo

- Use the local path (currently only `repo_type=local`).
- Build a file tree (capped at 80 000 chars for the structure prompt).
- Extract README.
- **Code analysis** (`wiki_analysis.py`, `large` tier only): classifies every `.java` file into a Java package and categorises it as controller / service / entity / enum / DTO. Counts methods, endpoints. Produces a human-readable `analysis_report`.
- **Callgraph analysis** (`large` tier only): walks `@Autowired` / field-injected service dependencies and produces a per-package `calls` / `called_by` graph.

### Phase 3 — Determine wiki structure (1 LLM call)

- Feeds the analysis report, file tree, README, and (for `large` tier) the callgraph summary to a single LLM call.
- The LLM returns an XML `<wiki_structure>` document with `<sections>` (large only) and `<pages>` — this defines the page list for the job.
- Repository guidance is appended, so structural prescriptions like "group these packages as one section" take effect here.
- The raw response is saved to `…/debug/structure_response.xml` for diagnosis if parsing fails.

### Phase 4 — Generate pages

- `large` tier: 4 LLM calls per page (the multi-round pipeline detailed in §3).
- `medium` / `small` tier: 1 LLM call per page (the concise `page_standard.md` prompt).

### Phase 5 — Cross-reference synthesis (4 LLM calls)

After all per-page content exists, four synthesis passes produce pages whose scope is the whole repo:

- **Architecture Overview** — calls `arch_overview` prompt with all page summaries + callgraph summary.
- **API Reference** — calls `api_reference` prompt with the full endpoint list extracted from `analysis_report`.
- **Business Flows** — calls `business_flows` prompt with page summaries + callgraph (skipped if no callgraph).
- **Data Aggregation Patterns** — calls `data_aggregation` prompt with an entity index scraped from completed pages; this page documents transitive aggregation chains that aren't visible from any single module's source.

### Phase 6 — Revision pass (2 LLM calls per page)

Two passes over the per-page set to propagate cross-page knowledge:

1. **Extract key facts** — for each completed page, run `extract_key_facts` to get a compact bullet list of the non-obvious claims the page makes.
2. **Revise** — for each page, gather key facts from its callgraph neighbours, call `revise_page` to re-emit the page with those neighbour facts in its Reverse References / Cross-Module Dependencies sections. If the revision shrinks the page more than 20 %, the original is kept.

### Postprocess

- `generate_index_page` emits an `INDEX.md` from the manifest.
- `backfill_cross_links` scans every page and turns mentioned module names into Markdown links to the correct page ID.

## 3. Large-tier per-page generation

For `tier=large`, Phase 4 runs **four LLM calls per page** plus an optional enhance call. This is a ~4× cost premium over the single-shot path used by `medium`/`small`, but it is what distinguishes a wiki that prevents hallucinations from one that merely looks plausible.

```mermaid
sequenceDiagram
    participant J as Job runner
    participant FS as File classifier
    participant L as LLM (claude -p)
    participant D as Disk

    J->>FS: collect_package_files(page_info, packages_data, repo_path)
    FS-->>J: { controllers, services, entities, enums, dtos } for this page

    Note over J,L: Round 1 — API & business logic
    J->>L: round1_api prompt<br/>(controllers + services, up to 60KB each)
    L-->>J: api_analysis (~15-25KB)

    Note over J,L: Round 2 — Data model + reverse refs (agentic)
    J->>L: round2_data_model prompt<br/>(entities + enums + DTOs, tool access)
    L-->>J: data_model_analysis (~15-25KB)

    Note over J,L: Round 3 — Cross-module relations
    J->>J: format_callgraph_for_page(packages, callgraph)
    J->>L: round3_relations prompt<br/>(callgraph context + page catalog)
    L-->>J: relations_analysis (~10-15KB)

    Note over J,L: Round 4 — Compose final page
    J->>L: round4_compose prompt<br/>(R1 + R2 + R3 + page catalog, agentic)
    L-->>J: final_markdown (~25-35KB)

    alt length < 15KB and total_files > 5
        Note over J,L: Round 5 — Enhance (optional)
        J->>L: page_enhance prompt<br/>(current_content + agentic supplements)
        L-->>J: enhanced_markdown
    end

    J->>D: write pages/<page-id>.md + update manifest.json
```

### How files are chosen for a page

Each page's per-round prompts are fed **full source content of a curated file set** — not RAG chunks, not file paths, not descriptions. Selection is driven by the `<packages>` tags the structure LLM emits for each page.

Pre-work in Phase 1 built a `packages_data` dict keyed by Java package name. For each package, `analyze_codebase()` classified its files by heuristics (`*Controller.java`, `@Entity`, naming, annotations) into buckets (controllers / services / entities / enums / dtos / repos / configs).

Then `collect_package_files(page_info, packages_data, repo_path)` merges the buckets across every package tag on the page and reads the files off disk.

Each round receives different buckets:

| Round | Buckets fed | Byte cap (per bucket) |
|---|---|---|
| R1 API + business logic | controllers, services | 60 KB each |
| R2 Data model + reverse refs | entities, enums, DTOs | 40 KB / 20 KB / 40 KB |
| R3 Cross-module relations | (callgraph slice, not files) | — |
| R4 Compose | R1 + R2 + R3 outputs + `source_files_list` + page catalog | 40 / 30 / 20 / 15 KB |

Every round also runs with `cwd=<repo>` and `--allowedTools Read Grep Glob`, so the LLM can supplement with agentic exploration — the canonical example is Round 2's reverse-reference hunt, which greps across packages the classifier didn't tag. The classified buckets are the authoritative input; tools fill gaps.

**Why package tags are load-bearing:** if the structure LLM mis-assigns packages to a page, the per-page LLM gets the wrong source files and the page quality collapses — even though the classifier and LLM tools are still correct. That's why Phase 3 (structure determination) carries disproportionate quality weight.

### Round 1 — API & business logic

**Input:** all controller + service files in this page's packages, capped at 60 KB of full source.

**Output (15–25 KB):** every REST endpoint with method, path, request/response types; business-logic narrative; transaction boundaries, async/scheduled hooks. A curated interpretation, not the page itself.

### Round 2 — Data model + reverse refs + aggregation patterns

**Input:** entities, enums, and DTOs classified into this page's packages, up to 40 KB each.

**Key design:** this prompt is **agentic** — it explicitly tells the LLM to `Grep` / `Glob` / `Read` *outside* the supplied files, because the interesting data-model content often lives in other packages.

Sections produced: entity list, enum list, DTO hierarchy, direct relationships, **external / reverse references** (grep across the whole codebase for any module referencing this one's entities/DTOs), **aggregation patterns** (classes that walk a reference graph and aggregate composites — `*RevisionService`, `*SnapshotService`, `extractAll*`, `getProviderIDsOf`).

**Output:** 15–25 KB. This round is the main reason a generated page knows about transitive chains like `Certificate → TLSServiceConfiguration.certId → PacketTransportConfig.tlsConfigID → CampusConfigPackageRevisionDto` — content the source of the Certificate module alone would never reveal.

### Round 3 — Cross-module relations

**Input:** pre-computed callgraph slice for this page's packages — who calls us, whom do we call, typical entry points.

**Output (10–15 KB):** inbound dependencies table, outbound dependencies table, sequence diagrams for the top 1–2 cross-module flows. Smaller than R1/R2 because the input is already structured — the LLM is narrating a graph, not extracting from raw code.

### Round 4 — Compose final page

**Input:** R1 + R2 + R3 outputs + source-files list + page catalog. Runs with `cwd=<repo>` and tool access so the LLM can Grep/Read for any details the prior rounds missed.

**The LLM must emit:**

1. Header `<details>` block with source files.
2. `# Title`.
3. Dependency banner blockquote: `Depends on:` / `Used by:` / `Shared entities:` with Markdown links.
4. **Summary** (2–3 sentences).
5. **Business Flows** (2–3 named flows with a Mermaid `sequenceDiagram` for the most important one).
6. **Architecture** (Mermaid `graph TD`).
7. **Cross-Module Dependencies** table.
8. **Key API Endpoints** table (top 10–15).
9. **Core Data Model** Mermaid `erDiagram`.
10. **Reverse References — Who Uses This Module's Data** table (populated from R2).
11. **Implementation Notes** (2–3 design decisions or gotchas).

**Output:** 25–35 KB. Every module mention must be a link (`[Module Title](./page-id.md)`), and every claim must carry a `Sources: [file.ext:line_range]()` citation.

### Round 5 — Enhance (optional)

If the composed page is < 15 KB *and* the page has > 5 source files, a `page_enhance` prompt runs with the current content; the LLM uses tool access to pull in additional source detail.

### Why four rounds beats one big prompt

1. **Prompt size ceiling.** R1's controller + service content alone can be 120 KB; adding data model and callgraph blows past any reasonable context window.
2. **Tool budget.** R2's agentic reverse-reference search takes 20+ Grep/Read hops. A single-round prompt that also composes has no "room" for this.
3. **Role separation.** Each round has a narrow job (extract, analyse, relate, narrate). Reduces drift.
4. **Partial reuse.** R1/R2 outputs are structured enough to feed into Phase 6's revision pass.

`small`/`medium`-tier pages (single-shot `page_standard.md`) average 15–20 KB with shallow reverse-refs; `large`-tier pages (the 4-round pipeline) average 25–35 KB with explicit indirect reference chains, transitive aggregations, and verified citations.

## 4. Context pack per LLM call

Every per-page LLM call sees a layered context stack:

```mermaid
graph TD
    A[Pre-classified source files<br/>full content, not chunks] --> P[Prompt to LLM]
    B[Callgraph slice<br/>package-level dependencies] --> P
    D[Agentic tools<br/>Grep / Glob / Read<br/>live repo at cwd=repo_path] --> P
    E[Repository guidance<br/>~/.prelude/guidance/&lt;key&gt;.md<br/>appended to every prompt] --> P
    F[Page catalog<br/>for cross-linking] --> P

    style A fill:#c8e6c9
    style B fill:#c8e6c9
    style D fill:#ffe0b2
    style E fill:#f8bbd0
    style F fill:#c8e6c9
```

- **Green (pre-computed, static):** classified files, callgraph, page catalog. The authoritative input.
- **Orange (agentic):** live tool access with `cwd` set to the target repo. The LLM can Grep/Read/Glob anything it wants. This subsumes the role of an embedding/RAG retrieval step (which was removed when the project locked to `claude-code-subscription`).
- **Pink (guidance):** the user's per-repo hints (§5).

## 5. Repository guidance — wiring

```mermaid
graph TD
    A[Request arrives] --> B{request.custom_guidance set?}
    B -- yes --> C[Use UI-supplied text]
    B -- no --> D[Read ~/.prelude/guidance/<key>.md]
    D -- file exists --> E[Use file text]
    D -- missing --> F[Empty guidance]
    C --> G[Store on job.guidance]
    E --> G
    F --> G
    G --> H[append_guidance prompt, job.guidance]
    H --> I[Every LLM call in the job]

    style B fill:#fff9c4
    style G fill:#c8e6c9
```

- **File location:** `~/.prelude/guidance/<repo_type>__<owner>__<repo>.md`. Prelude-managed (not in the target repo); back up if you want it under version control.
- **UI override:** `custom_guidance` field on `/api/wiki/generate` wins over the file. `custom_guidance_save=true` writes the UI text back to the file.
- **Endpoints:** `GET /api/wiki/guidance?local_path=…` returns current file text. `POST /api/wiki/guidance` saves text to the file. `POST /api/wiki/guidance/regenerate` archives the current cache, saves new guidance, and starts a fresh job in one call.
- **Size cap:** 32 KB.
- **No parser.** The guidance is appended wholesale to every prompt under the heading `## Repository-specific guidance`. No tag-based routing, no selective injection — modern LLMs ignore irrelevant sections, and the per-repo file is small enough that the token cost is negligible (~1 % of the overall prompt).

## 6. LLM provider

Only `claude-code-subscription` is supported. `wiki_llm.call_llm` raises `ValueError` for any other provider value.

```mermaid
graph TD
    CALL[call_llm prompt, cwd] --> CCS[subprocess: claude -p<br/>cwd=repo_path<br/>--disallowedTools Write Edit NotebookEdit]

    style CCS fill:#ffe0b2
```

- Forks a `claude -p` subprocess so the host's Claude Code subscription handles inference. The subprocess inherits the parent process's env, so authentication uses (in priority order) `ANTHROPIC_API_KEY` → `CLAUDE_CODE_OAUTH_TOKEN` → macOS keychain.
- `cwd=<repo_path>` so Read/Grep/Glob tools reach the target source, not the Prelude directory.
- `--disallowedTools Write Edit NotebookEdit` so the LLM must return the page content as text rather than calling the Write tool and producing a "please approve file write" stub.
- 2 retries with 5 s backoff. Rate-limit failures surface as `failed`; a re-POST of the same generate request auto-resumes from completed pages on disk.

(Earlier versions multiplexed across openai / google / ollama / openrouter / vLLM. Those branches were removed when the agentic Round 2 reverse-reference search proved incompatible with anything but Claude Code's tool surface.)

## 7. Storage, cache, resume

```mermaid
graph TD
    A[Job starts] --> B[Compute cache key<br/>type__owner__repo__lang]
    B --> C{manifest.json exists?}
    C -- no --> D[Run Phase 3 to determine structure]
    C -- yes --> E[Load manifest.wiki_structure]
    E --> F[For each page: read pages/<id>.md from disk]
    F --> G{all N pages on disk?}
    G -- yes --> H[Mark job COMPLETED from cache<br/>skip Phase 4-6]
    G -- partial --> I[Resume: skip completed pages<br/>regenerate missing]
    G -- none --> J[Fresh generation of all pages]
    D --> J

    style H fill:#c8e6c9
    style I fill:#fff9c4
    style J fill:#ffe0b2
```

Layout:

```
~/.prelude/wikicache/
  local__local__my_project__en/
    manifest.json               # wiki_structure + page metadata
    pages/
      page-policy-overview.md
      page-conditions.md
      page-certificates.md
      ...
    debug/
      structure_response.xml    # raw LLM output on parse failure
```

- **Manifest** holds the full `wiki_structure` (sections + pages) and per-page status.
- **Pages** are independent `.md` files so a failed run can resume *per page*, not per job.
- **Resume behaviour:** re-POSTing the same `/api/wiki/generate` body is the canonical way to resume. The job loads the manifest, reads every page file, and regenerates only the missing ones. This survives Claude subscription rate limits (which consistently hit on 4–5-hour runs) and network blips.

## 8. Key API endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST`   | `/api/wiki/generate` | Start a generation job. Returns `{job_id, status: "pending"}`. Accepts `tier` (`large`/`medium`/`small`), `page_count`, `custom_guidance`, `custom_guidance_save`. |
| `GET`    | `/api/wiki/status/{job_id}` | Poll progress. Returns status, pages completed/total, current step, wiki structure, completed page content. |
| `DELETE` | `/api/wiki/jobs/{job_id}` | Cancel a running job. |
| `GET`    | `/api/wiki/guidance?local_path=<p>` | Read the per-repo guidance file. |
| `POST`   | `/api/wiki/guidance` | Save guidance text. |
| `POST`   | `/api/wiki/guidance/regenerate` | Atomic: cancel any running job for this repo + archive existing cache + save new guidance + start a fresh generation. |
| `GET`    | `/api/wiki_cache?owner=&repo=&repo_type=&language=` | Read the cached wiki blob (manifest + all page content) for the UI. |
| `POST`   | `/api/wiki_cache` | Write a wiki cache (used internally; UI doesn't normally call this). |
| `DELETE` | `/api/wiki_cache?...` | Drop a cached wiki. |
| `GET`    | `/api/processed_projects` | List every wiki on disk under `~/.prelude/wikicache/` (drives the home page). |
| `POST`   | `/export/wiki` | Export a wiki as a zip. |
| `GET`    | `/health` | Liveness probe. |
| `GET`    | `/api/wiki/lookup/list` / `…/{key}` / `…/page/{key}/{id}` / `…/search/{key}` | Read-only lookup API for external consumers (Claude Code skills, MCP servers). |

## 9. File map

```
api/
  main.py                 # uvicorn entrypoint, dev-mode watchfiles patch
  api.py                  # FastAPI routes
  wiki_generator.py       # Job orchestrator; Phases 1, 3, 4
  wiki_llm.py             # claude -p subprocess; deep_generate_page; Phases 4-6
  wiki_analysis.py        # Phase 1 static analysis; structure XML parser
  wiki_guidance.py        # Read/write/resolve/append the guidance text
  wiki_storage.py         # ~/.prelude/wikicache layout (incl. set_storage_dir_override)
  wiki_modules.py         # Multi-module discovery + tier classification (feat/multi-module)
  wiki_postprocess.py     # INDEX.md + cross-link backfill
  wiki_prompts/           # All LLM prompt templates
    structure.md / structure_deep.md
    structure_format_concise.md / structure_format_comprehensive.md
    round1_api.md / round2_data_model.md / round3_relations.md / round4_compose.md
    page_standard.md / page_enhance.md
    arch_overview.md / api_reference.md / business_flows.md / data_aggregation.md
    arch_overview_condensed.md / arch_overview_repo.md   # multi-module
    guidance_scoping.md                                   # multi-module
    extract_key_facts.md / revise_page.md

src/
  app/[owner]/[repo]/page.tsx       # Repo page; hosts the Guidance editor modal
  app/api/wiki/projects/route.ts    # Server-side proxy to /api/processed_projects
  utils/backendUrl.ts               # Derives backend URL from window.location + NEXT_PUBLIC_BACKEND_PORT
  utils/websocketClient.ts          # WS client for chat completions

start.sh                  # Boots backend + frontend; sources .env / .env.local
.env.example              # Template for PORT / FRONT_PORT overrides
docs/MULTI_MODULE_DESIGN.md   # In-progress multi-module + tiered generation spec
```

---

## License

MIT. See [LICENSE](LICENSE).

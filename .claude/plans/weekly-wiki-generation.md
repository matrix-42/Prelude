# Plan: Weekly Deep Wiki Generation

## Context
- Target: large enterprise Java codebase (2300+ files, 62 packages)
- Runs weekly as a batch job — no time/token budget constraints
- Goal: comprehensive, domain-aware documentation that covers every significant module
- Current problem: LLM generates generic architecture pages, misses actual business domains

## Design Principles
1. **Domain-first, not pattern-first** — pages should map to business modules (Policy, Inventory, Host) not generic patterns (Controller Layer, DAO Patterns)
2. **Data-driven structure** — use package statistics, controller counts, entity counts to decide what deserves its own page
3. **Multi-round generation** — analyze code first, then plan structure, then generate each page with deep context
4. **Each page gets dedicated RAG context** — retrieve code specifically relevant to that module, not generic snippets

## Pipeline: 4 Phases

### Phase 1: Code Analysis (new)
**Goal:** Build a rich understanding of the codebase before asking the LLM to plan anything.

This is purely programmatic — no LLM calls. Produces a structured analysis report.

**What to extract:**
```
For each package:
  - File count
  - Key class names (Controllers, Services, Entities, Repos, DTOs)
  - REST endpoints (grep @RequestMapping, @GetMapping, @PostMapping, etc.)
  - Entity relationships (grep @Entity, @ManyToOne, @OneToMany)
  - Spring annotations (@Service, @Component, @Configuration)
  - Package description (inferred from class names)

Cross-cutting:
  - Total controller count, grouped by package
  - Total entity count
  - gRPC services (grep .proto files, gRPC stubs)
  - Spring config files
  - Database repos (grep extends Repository/JpaRepository)
```

**Output format:** A structured text report like:
```
=== Package: policyservice (204 files) ===
Controllers: PolicyController, PolicyPackageController, PolicyBlockController,
             ConditionObjectController, ConfigurationObjectController, PersistentAgentSettingController
Services: PolicyService, PolicyPackageService, PolicyBlockService
Entities: PolicyEntity, PolicyPackageEntity, PolicyBlockEntity
REST endpoints:
  GET /api/v3/policy/list
  POST /api/v3/policy
  PUT /api/v3/policy/{id}
  ...
DTOs: PersistentAgentRegistrationConfigDto, SupplicantEasyConnectConfigDto, ...
```

**Implementation:** New function `analyze_codebase(repo_path) -> str` in `wiki_generator.py`.
Uses grep/regex on Java files — no LLM needed. Fast (~seconds).

**Why this matters:** This report replaces the raw file tree in the structure prompt.
Instead of the LLM seeing 2300 file paths and guessing what's important,
it sees a summarized report with file counts, class roles, and API endpoints.

### Phase 2: Structure Planning (1 LLM call, enhanced prompt)
**Goal:** LLM decides wiki structure based on the analysis report, not raw file tree.

**Prompt changes:**
- Replace raw file tree with Phase 1 analysis report
- Include explicit instructions:
  - "Each package with 20+ files SHOULD get its own page or be part of a grouped page"
  - "Do NOT create generic pattern pages (e.g., 'Controller Layer Design', 'DAO Patterns')"
  - "Focus on BUSINESS DOMAINS and FUNCTIONAL MODULES"
  - "Prioritize pages by module size — larger modules deserve more detailed coverage"
  - "Target {N} pages where N = number of packages with 10+ files, minimum 15, maximum 30"
- Include package size ranking so the LLM can see relative importance
- Include the controller list so the LLM understands the API surface

**Expected output:** 15-25 pages organized by business domain, not architecture layers.

### Phase 3: Per-Page Deep Generation (N LLM calls, multi-round)
**Goal:** Each page gets thorough, code-grounded content.

**Current approach (single round):**
```
1 LLM call per page with RAG context (~20 code chunks)
→ produces 6-10K chars per page
```

**New approach (multi-round per page):**

Round 1 — **Code Survey** (new):
```
Prompt: "Here are the key files for the {module_name} module:
{list of files with first 50 lines of each}
Summarize: what are the main classes, their responsibilities,
how they interact, key data structures, and API endpoints."

→ LLM returns a structured analysis of the module
```

Round 2 — **Detailed Page Generation**:
```
Prompt: "Based on this module analysis:
{Round 1 output}

And this relevant source code:
{RAG-retrieved chunks — increase from top-20 to top-40}

Generate a comprehensive wiki page for '{page_title}'.
Include: architecture diagrams, API tables, data model diagrams,
sequence diagrams for key flows, configuration details."

→ LLM returns the full wiki page (target: 15-30K chars per page)
```

Round 3 — **Enhancement pass** (optional, for high-importance pages):
```
Prompt: "Review this wiki page and enhance it:
{Round 2 output}

Add:
- Missing sequence diagrams for complex flows
- API endpoint tables with parameters and response types
- Configuration tables with defaults and descriptions
- Any cross-references to related modules
- Entity relationship diagrams if entities are involved"

→ LLM returns enhanced page
```

**Token budget per page:**
- Round 1: ~5K input, ~3K output = ~8K tokens
- Round 2: ~15K input (analysis + RAG), ~15K output = ~30K tokens
- Round 3: ~20K input, ~10K output = ~30K tokens (optional)
- Total per page: ~40-70K tokens
- For 20 pages: ~800K-1.4M tokens total (very affordable for weekly batch)

### Phase 4: Cross-Reference & Index Generation (1-2 LLM calls)
**Goal:** Generate overview pages that tie everything together.

After all individual pages are generated:

**4a. Architecture Overview page:**
```
Prompt: "Here are summaries of all {N} wiki pages generated:
{title + first paragraph of each page}

Generate an Architecture Overview page that:
- Shows how all modules relate to each other
- Includes a high-level system architecture Mermaid diagram
- Provides a module dependency diagram
- Lists the main data flows across modules"
```

**4b. API Reference index:**
```
Prompt: "Here are all REST controllers and endpoints found:
{Phase 1 controller/endpoint list}

Generate an API Reference page with:
- Grouped endpoint tables by module
- HTTP methods, paths, descriptions
- Authentication requirements per endpoint group"
```

---

## Implementation Plan

### Files to modify/create:

1. **`api/wiki_generator.py`** — Main changes:
   - New function: `analyze_codebase(repo_path: str) -> str`
   - New function: `survey_module_code(rag, page_info, repo_path) -> str` (Round 1)
   - Modified: `run_wiki_generation()` to use new multi-phase pipeline
   - Modified: structure prompt to use analysis report
   - Modified: page generation to use multi-round approach
   - New config constants: `MAX_PAGES`, `ENABLE_ENHANCEMENT_PASS`, `RAG_TOP_K`

2. **`api/wiki_generator.py`** — New prompt templates:
   - `CODE_ANALYSIS_PROMPT` — not needed, purely programmatic
   - `WIKI_STRUCTURE_PROMPT_V2` — enhanced with analysis report
   - `MODULE_SURVEY_PROMPT` — Round 1 per-page
   - `WIKI_PAGE_PROMPT_V2` — Round 2 with module survey context
   - `WIKI_PAGE_ENHANCEMENT_PROMPT` — Round 3
   - `ARCHITECTURE_OVERVIEW_PROMPT` — Phase 4a
   - `API_REFERENCE_PROMPT` — Phase 4b

3. **`api/data_pipeline.py`** — Minor: increase `retriever.top_k` for deep mode

4. **`api/api.py`** — Add `deep_mode: bool` parameter to `WikiGenerateRequest`

### Configuration:

```python
# In WikiGenerateRequest or as env vars
deep_mode: bool = False          # Enable multi-round generation
max_pages: int = 20              # Target page count (auto-adjusted by analysis)
enhancement_pass: bool = True    # Enable Round 3 enhancement
rag_top_k: int = 40              # Chunks per RAG query in deep mode
max_concurrent_pages: int = 3    # Parallel page generation
```

### Migration:
- Default behavior unchanged (`deep_mode=False` → current single-round)
- `deep_mode=True` → new multi-round pipeline
- Both use the same caching and status polling APIs
- Frontend needs no changes — just pass `deep_mode=true` in the request

### Estimated Runtime (20 pages, deep mode):
| Phase | LLM Calls | Est. Time |
|-------|-----------|-----------|
| 1. Code Analysis | 0 (programmatic) | ~5 seconds |
| 2. Structure Planning | 1 | ~30 seconds |
| 3. Page Generation (20 pages × 2-3 rounds, 3 concurrent) | 40-60 | ~15-25 minutes |
| 4. Cross-Reference | 2 | ~1 minute |
| **Total** | **43-63** | **~20-30 minutes** |

### Estimated Token Usage (20 pages):
| Phase | Tokens |
|-------|--------|
| 1. Code Analysis | 0 |
| 2. Structure Planning | ~30K |
| 3. Page Generation | ~800K-1.2M |
| 4. Cross-Reference | ~40K |
| **Total** | **~900K-1.3M tokens** |

At typical vLLM pricing this is negligible for a weekly run.

### Testing:
1. Test Phase 1 independently: `analyze_codebase("/repos/fortincm_webservice")` → verify output covers all 62 packages
2. Test Phase 2: verify structure has 15-25 domain-focused pages, no generic pattern pages
3. Test Phase 3 Round 1: verify module survey captures key classes and flows
4. Test Phase 3 Round 2: verify page content is code-grounded with citations
5. Test full pipeline end-to-end: verify 20+ pages, all major modules covered
6. Compare with my ideal 19-page hierarchy above

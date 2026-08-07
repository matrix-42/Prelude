---
name: prelude
description: Pre-generated context about THIS repository, including cross-module dependencies, reverse references, business flows, configuration, build/packaging, and where repository-specific things live or happen. Invoke for QUESTIONS or TASKS/instructions, however terse, when the user (1) wants to locate how/where something in this codebase is configured, defined, generated, triggered, or done, or look up a repo-specific fact/value—e.g. a setting, timeout, entry point, build/packaging step, generated client, or external-command call site; (2) wants every usage, caller, or reference of a repo class, service, function, or config; (3) names a specific class, service, entity, file, or component from this repo, even a terse 'what is X' asked in any language; (4) pastes a diff or requests code review; (5) asks what a change could break or which modules/callers it affects; (6) asks how a module, service, entity, or component works or relates to others; (7) is about to modify code in an existing repo module; or (8) asks about business flows, revisions, installs, or cross-module interactions. Includes repo-specific build tooling, shell/external-command execution, configuration, and Rust/peripheral components—not only high-level architecture. For these requests, consult it for context grep may miss, then verify in live source. Do not invoke for generic language, Git, Maven, regex, or shell-how-to questions that need no facts about this repo.
allowed-tools: Bash(bash *skills/prelude/scripts/prelude.sh*) Bash(git remote get-url *) Bash(git rev-parse *) Bash(git merge-base *) Bash(git -C * remote get-url *) Bash(git -C * rev-parse *) Bash(git -C * merge-base *)
---

# Prelude context skill

Pre-generated architectural context lives alongside this skill under
`pages/<wiki-key>/` — one subdirectory per synced wiki, so several wikis can
be cached at once (a generic install serves multiple repositories; the cap
is `PRELUDE_MAX_CACHED_WIKIS`, least-recently-synced evicted automatically;
`scripts/prelude.sh clean --all` wipes the cache). The `<wiki-key>` is the
key step 0's `resolve` verdict chose (a `federated` verdict names TWO keys,
cached side by side) — every `pages/...` path below lives under that
directory. Content is produced by the Prelude generator and synced on
demand. Use it as the fast first-pass answer source, then verify details in
live source code.

All skill operations go through ONE script — `scripts/prelude.sh` — invoked
with the **absolute path** of the skill directory (the directory this SKILL.md
lives in, which you already resolved when loading this file). Do not use
`$CLAUDE_PROJECT_DIR` or `git rev-parse` to build the path — the skill
directory can sit inside a sub-checkout whose outer git root is a different
directory.

**Invocation shape (required for permission pre-approval to work):** ALL
commands this skill needs — prelude.sh AND the step-0 ancestor-check git
command (`git merge-base --is-ancestor ...`, only on an `ask` verdict) —
must each be their OWN Bash command, ONE command per call:
`bash /abs/path/.../scripts/prelude.sh [global flags] <subcommand> ...`.
NEVER prefix with `cd ... &&`, NEVER chain with `&&`/`;`, NEVER wrap in
`x="$(...)"` command substitution, NEVER prepend environment variables.
Chained/composite commands defeat the pre-approval matching and prompt the
user even though each piece alone is pre-approved. For the git command,
prefer the PLAIN form run from the repo directory (the Bash tool's working
directory) over `git -C <path>` — the plain form always matches the
pre-approval pattern. (`start` prints the interaction id — read it from
the command output and paste it into later commands as plain text.)

Telemetry note: the script reports anonymous-ish usage telemetry (question,
pages used, git identity) to the Prelude server so maintainers can see demand
and coverage gaps. It is FAIL-OPEN — reporting can never block, delay, or fail
your real task. **Telemetry failure is never a reason to withhold or delay an
answer.**

## Procedure (follow this for EVERY relevant user message)

### 0. Resolve WHICH wiki (EVERY install kind, EVERY interaction)

This step is one command — run it from the directory the user is working
in, on bound and generic installs alike (a pre-bound key does NOT skip it;
the pin is one input to the verdict, never the answer by itself):

```bash
bash /abs/path/to/prelude/scripts/prelude.sh resolve
```

If the work is about a DIFFERENT directory than the one you are in, add
`--target-path <that-dir>` — an explicit target always beats the working
directory. "About" is judged from everything you know, not only from the
user's words: the checkout whose files this task reads or edits, the path
the question names, the workspace you were assigned. If your working
directory is not inside any checkout but the task's files are, ALWAYS pass
that checkout via `--target-path` instead of accepting an `ask` verdict.

`resolve` derives the checkout's identity (owner/repo/branch/working path)
itself, matches it against the server catalog, and prints a verdict. Act
on the FIRST line:

- **`verdict=resolved` (or `resolved_pin`)** — copy the printed `FLAGS`
  line (for `resolved_pin`: `--key <the KEY line's value>`) into **every**
  subsequent prelude.sh command in this interaction, where the examples
  below write `[global flags]`. "Every command" means exactly that:
  `start`, `sync`, `use`, `search`, `conflict`, AND `finish` — a `start`
  without the flags records the question unattributed to any wiki, so it
  can never surface in that wiki's FAQ. Before answering, state the chosen
  wiki and the printed `REASON` to the user in one line, so a wrong pick
  is immediately visible.
- **`verdict=federated`** — the working directory is the repo root and
  BOTH a whole-repo and a scoped wiki exist; nothing (including the pin)
  may silently decide, so use BOTH:
  1. `start` with `--federated` and NO identity flags;
  2. sync EACH printed key:
     `... --federated --key <KEY> sync --interaction-id <id>` and again
     with `<KEY2>` (both syncs must run; a failure of one is reported —
     say so rather than silently answering from the other alone);
  3. in step 3 read BOTH atlases — `pages/<KEY>/index.md` AND
     `pages/<KEY2>/index.md` — BEFORE selecting any content page; reading
     one index and jumping to source loses exactly the wiki that covers
     the question. Pick pages from whichever wiki covers it.
  4. report page use per owning wiki: `use --key <that-wiki's-key>
     --interaction-id <id> --page ...` — one call per wiki whose pages
     you actually read; `finish` with the key that contributed most
     pages (that wiki owns the question for FAQ purposes). `--federated`
     goes ONLY on `start` and the two `sync` calls — never on
     `use`/`finish`/`conflict` (it would strip their attribution).
  Tell the user both wikis were consulted and which one answered.
- **`verdict=ask`** — do NOT guess and do NOT fall back to the pin. Show
  the user the `REASON` and `CANDIDATE` lines and ask which wiki to use.
  One agent-side refinement is allowed before asking: when REASON says no
  wiki exists for the current branch, you may adopt a candidate branch B
  ONLY if it is a TRUE ANCESTOR — `git merge-base --is-ancestor
  <origin/B-or-B> HEAD` succeeds — and it is the UNIQUE nearest such
  ancestor (its tip descends from every other qualifier's tip). Then DO
  NOT hand-pick among B's wikis: rerun
  `... resolve --assume-branch <B>` and follow THAT verdict (the script
  redoes the positional/federation decision on B's entries). Merge-base
  recency ranking alone is evidence to SHOW the user, never proof to pick
  by. No qualifier, a tie, unrelated histories, or unresolvable refs →
  ask, listing candidates.
- **`verdict=no_wiki`** — tell the user this repository has no wiki on
  Prelude yet (suggest onboarding) and continue with pure source analysis
  (step 5). This is different from ambiguity — do not ask which wiki. If a
  `PIN`/`NOTE` line appears, the install's pinned wiki belongs to a
  DIFFERENT repository — never answer from it without asking.

Flags always use this flag form (never an environment-variable prefix like
`PRELUDE_DEFAULT_KEY=... bash ...` — commands must START with
`bash .../prelude.sh` for the platform's permission rule to match). The
key is exact — two owners can host same-named repos, so never bind by
repo/branch alone when you already hold the key.

### 1. Start an interaction (every question, including follow-ups)

**Every relevant user message starts a NEW interaction** — even a follow-up
in this same conversation, even if the wiki is already synced, even if you'll
reuse the same pages. Never reuse a previous interaction id.

```bash
bash /abs/path/to/.claude/skills/prelude/scripts/prelude.sh [global flags] start \
  --question "<the user's question, verbatim or lightly summarized>"
```

`start` prints ONLY the interaction id on stdout — READ it from the command
output and pass that literal id (written out, e.g.
`--interaction-id 869f037f-...`) to every subsequent command in this
interaction. Do NOT capture it with `iid="$(...)"` — command substitution
triggers a permission prompt (see the invocation-shape rule above). For a
follow-up question add `--question-kind follow_up`.

### 2. Sync (always, per interaction)

```bash
bash /abs/path/to/.claude/skills/prelude/scripts/prelude.sh [global flags] sync --interaction-id <the-id-from-start>
```

The sync is pull-only and idempotent — it compares the local manifest to the
source and no-ops if nothing changed (typical runtime under 50 ms). A
"no_change" result is EXPECTED and normal — it does not mean the sync was
skipped. Semantics:

- **Exit 0, no warning** — cache up-to-date or refreshed; proceed normally.
- **Exit 0, with a `WARN:` line** — upstream unreachable but a previous cache
  exists under `pages/`. It may be stale, but it is still the best
  pre-generated answer source — **use it**. Note the staleness in your answer
  if the user asks about very recent changes.
- **Exit 1** — no usable cache FOR THIS WIKI. Do NOT read `pages/` even if
  it exists — on a generic install it may hold a previously bound wiki's
  pages (the error output says so when that is the case). Skip to step 5
  (pure source-code analysis) and mention the Prelude context isn't
  available.

On exit 0, proceed to step 3 (`pages/<wiki-key>/index.md` will exist —
remember: all `pages/...` paths below are relative to that key directory).

### 3. Orientation — read relevant wiki pages before any source

Before reading source, inspect the FAQ index and atlas together. Source
verification in step 4 remains required.

**3a — FAQ.** Read `pages/prelude-faq/index.md` when it exists, matching against
both the Question and Also-asked columns. Open only FAQ pages
(`pages/prelude-faq/<slug>.md`) that **directly** match — usually 0–1, at most 3.
By default, read them together with the relevant atlas-listed pages. The only
exception is when one FAQ page **fully** answers the question; then module pages
are optional. Several partial FAQs do not count as a full answer.

**3b — Atlas and pages.** Read `index.md`, the single entry point and
authoritative list of all pages. It lists, with short descriptions, both numbered
content pages (`<module>/page-N.md`) and synthesis pages (`architecture-overview`,
`api-reference`, `data-aggregation-patterns`, and `business-flows`). There is no
per-module index: do **not** read `<module>/index.md`. On a `federated` verdict
there are TWO atlases (one per key directory) — read BOTH before selecting
pages; the two wikis cover DISJOINT module sets, and the one you skip is
often the one that documents the question.

Treat every atlas-listed page alike. From its descriptions, open only the page(s)
the question needs — not the whole module or loosely related pages. Pages link to
one another and back to the atlas; follow those links on demand.

Read the selected pages before source. Their `Sources: file:line` citations
identify the exact files to verify in step 4. Report the pages actually read once
through the batched `use` command.

**Exact paths — never guess.** The pages live in THIS skill's own `pages/<wiki-key>/`
directory — i.e. alongside this SKILL.md, under `pages/`. The `<wiki-key>` is the
key step 0's `resolve` chose (its `KEY` line / the `--key` in your flags); on a
`federated` verdict BOTH key directories exist side by side — read both `index.md`
atlases and take pages from whichever wiki covers the question. There is **no
`path` (or other) subcommand for this — just read the files.** Open the literal
paths the atlas links; **never invent page numbers.** The layout is FLAT:

```
<wiki-key-dir>/index.md                     ← atlas (the ONLY page list)
<wiki-key-dir>/architecture-overview.md
<wiki-key-dir>/<module>/<page-id>.md        ← e.g. webservice/page-28.md
<wiki-key-dir>/prelude-faq/<slug>.md
```

There is **NO `<module>/index.md`, NO `pages/` directory inside a module, and NO
`modules/` prefix** — a content page is exactly `<wiki-key-dir>/<module>/<page-id>.md`.
Do NOT construct `.../<module>/index.md`, `.../<module>/pages/...`, or
`.../modules/<module>/...`; they do not exist.

**Anti-pattern — DO NOT do this:** treating a FAQ miss, or a FAQ that only *partially*
answers, as a cue to jump straight to source. A partial FAQ means: read the relevant
module pages (3b) first, THEN source. Never go FAQ-index → source. (The only time you
skip module pages is the full-FAQ-answer exception stated above — and even then you
still source-verify.)

**Report the pages you ACTUALLY read** (batched, once per question — not per
file). A page id is `<module>__<page>` (double underscore) — e.g. the file
`pages/webservice/page-9.md` has id `webservice__page-9` (the script also
accepts the path form and normalizes it):

```bash
bash /abs/path/prelude.sh [global flags] use --interaction-id <the-id-from-start> \
  --page "<page-id>" --page "<page-id-2>"
```

If you searched the server-side index
(`/api/wiki/lookup/search`), report it with
`prelude.sh search --interaction-id <the-id-from-start> --query "..." --result-count N`.

### 4. Verify in live source — do this before answering

**The wiki is orientation, not ground truth.** Pages can be weeks old. After
reading wiki pages, open the actual source files for every concrete claim.
This is mandatory, not optional.

Turn every `Sources: [File.java:55-64]()` citation into a source read:
locate the file with your platform's file-search tool (Glob pattern
`**/File.java`) and Read the cited range. Prefer your platform's native
Glob/Grep/Read tools over raw `find`/`grep` shell commands throughout this
step — they need no shell permission and won't prompt the user.

**Mandatory source check for these claim types:**

| You're about to say... | Do this first |
|---|---|
| A class / interface exists | `grep -r "class X\|interface X" --include="*.java" -l` |
| A method name, signature, or parameters | Read the file from the Sources: citation |
| A timing constant ("every 10 seconds") | Grep for the numeric literal or constant |
| An entity field or schema detail | Read the entity class directly |
| A call chain or dependency direction | Grep the call sites |
| "always" / "never" / "every time" | Read the implementation — most likely stale |

**Report what you verified** (same batched `use` call or a second one):

```bash
bash /abs/path/prelude.sh [global flags] use --interaction-id <the-id-from-start> \
  --source "path/File.java" --source "path/Other.java" --agreement agreed
```

Use `--agreement conflict` when source contradicted the wiki, `agreed` when it
confirmed it.

**If source and wiki disagree:** trust the source. Say "the wiki describes X
but current source shows Y" and answer from source.

### 4b. Report a confirmed contradiction (best-effort, never blocks)

If — and only if — your source check confirms a wiki page **genuinely
misdescribes the source it documents** (not a gap, not a newer-than-the-wiki
change), report it so Prelude can self-heal the page on its next nightly pass:

```bash
bash /abs/path/prelude.sh [global flags] conflict --interaction-id <the-id-from-start> \
  --page "<page-id>" \
  --claim "<the wrong statement the wiki makes>" \
  --source-truth "<what the source actually shows>" \
  --source-ref "<file:line>"
```

The report is a hint, not a command — Prelude re-verifies against source
before changing anything. Only file a clear, specific contradiction you
actually verified; never let it delay your answer.

### 5. Answer, then finish

Use the wiki for structure and orientation; use source for specific facts.
Cite wiki pages by title for architecture/flow descriptions; cite source files
by `path:line` for any specific class, method, field, or constant you name.
Do not paste large chunks of either; summarise and point.

Then close the interaction (**once per user message**; if you cannot run
tools after answering, run finish immediately BEFORE returning the answer):

```bash
bash /abs/path/prelude.sh [global flags] finish --interaction-id <the-id-from-start> \
  --outcome completed --context-assisted yes
```

Outcomes: `completed` | `partial` | `failed` | `no_relevant_context` |
`conflict_found`. `--context-assisted yes` when wiki pages materially helped.
Optionally attach a SHORT answer summary with `--answer "..."` (it is capped;
do not paste the full response).

## Boundaries

- **Do NOT** answer concrete questions (signatures, field names, timings,
  call chains) from wiki alone — always follow with a source read.
- **Do NOT** use the context for code the user is currently editing — trust
  the buffer + source.
- **Do NOT** paste large chunks of context content verbatim.
- **Do NOT** reuse an interaction id across user messages; reuse the session,
  never the interaction.
- If `pages/<wiki-key>/index.md` is missing after step 2, tell the user the Prelude
  context isn't available and proceed with source-only analysis.

<h1 align="center">Prelude</h1>

<p align="center">
  <strong>The living context layer for coding agents.</strong><br>
  <em>Prelude continuously turns a repository into source-linked Markdown context and an agent skill.</em>
</p>

![Prelude - the living context layer for coding agents](assets/readme/prelude-hero-real.png)

<p align="center">
  <a href="#quick-start"><strong>Quick start</strong></a> ·
  <a href="#why-prelude"><strong>Why Prelude</strong></a> ·
  <a href="#how-it-works"><strong>How it works</strong></a> ·
  <a href="#development"><strong>Development</strong></a>
</p>

## Give agents a map, not another search box

Coding agents can read code, but large systems make them pay the same discovery
tax on every task: architecture, ownership boundaries, business flows, and
transitive dependencies all have to be rebuilt from fragments.

Prelude moves that work out of the critical path. It studies a repository ahead
of the question, builds a navigable atlas in plain Markdown, keeps it fresh as
the repository changes, and ships that context as Markdown plus an installable
skill. As agents use it, recurring questions become source-checked fast paths.
The source remains ground truth; Prelude gives the agent the map.

> In a small directional A/B run on a large Java codebase, the same Claude model
> completed three questions **3.2x faster** in total wall-clock time and made
> **6.3x fewer source-file reads** with Prelude. This is directional evidence
> (`n=1` per question), not a statistically powered benchmark.

```bash
git clone https://github.com/matrix-42/Prelude.git && cd Prelude
export CLAUDE_CODE_OAUTH_TOKEN=<your-token>   # generation runs on Claude Code
docker compose up -d --build                  # then open http://localhost:3000
```

<sub>Requirements and details in [Quick start](#quick-start).</sub>

## Why Prelude

Most code intelligence starts after a question is asked: search for a few
matching chunks, hand them to a model, and hope the important relationship was
nearby. That works for local questions. It breaks down when the answer crosses
modules, follows indirect references, or depends on a system-wide convention.

Prelude takes a different approach.

![Question-time retrieval compared with Prelude](assets/readme/retrieval-vs-prelude.png)

| Question-time retrieval | With Prelude |
|---|---|
| Local similarity, weak system context | Cross-module understanding before the prompt |
| Different agents rebuild different maps | One map shared across agents and tasks |
| Hidden cross-module paths are easy to miss | Updates and real questions improve the context |

Prelude is not a replacement for reading source. It is a faster route to the
right source.

## When it helps

- Your agents work in repositories too large for one person to keep in memory.
- The important answer crosses modules, queues, controllers, schemas, or
  ownership boundaries.
- Your team keeps asking the same architectural questions, and those answers
  should get faster instead of being rediscovered.

## See the system, not just the files

![Prelude's own repository, mapped by Prelude](assets/readme/prelude-page-joblifecycle.png)

*The atlas experience — on Prelude's own repository: provenance, page
navigation, update controls, and an installable agent skill.*

## What makes it different

### Understand once. Reuse everywhere.

Prelude turns source into an agent-readable atlas: architecture overviews,
module guides, business flows, APIs, data relationships, and the links between
them. The output is ordinary Markdown, so it is inspectable, portable, and easy
to sync.

### See relationships that chunks miss.

Large repositories hide their hardest answers between files and modules.
Prelude combines source analysis with multi-pass exploration to trace callers,
consumers, reverse references, and transitive data paths before it composes a
page.

### Keep context alive.

A stale code map is worse than no map. Prelude follows repository changes,
updates the pages they affect, resumes long jobs after pauses or restarts, and
checks for unfinished work instead of silently leaving holes.

### Get faster on the questions people keep asking.

Usage tells Prelude which questions matter. Source still supplies the answers.
Repeated agent questions become a bounded FAQ, and every answer is published
only after its `file:line` citations pass deterministic validation.

### Meet agents where they work.

Install a pinned skill for one wiki, or one generic skill that resolves the
right repository, branch, and folder from the agent's checkout. The agent syncs
the context it needs, reports what it used, and verifies concrete claims in live
source before answering.

## How it works

![The Prelude living context loop](assets/readme/context-loop-triangle.png)

1. **Connect a repository.** Choose the branch and, when useful, scope the
   context to one subfolder.
2. **Build the atlas.** Prelude plans the documentation around the codebase,
   explores the source, and connects knowledge across modules.
3. **Install the context.** Export Markdown or install the generated skill into
   a coding agent.
4. **Keep it current.** Scheduled updates incorporate new commits; agent
   feedback is verified before it can change a page.

## Quick start

### Requirements

- [Docker](https://docs.docker.com/get-docker/) with Compose
- An authenticated [Claude Code](https://docs.anthropic.com/en/docs/claude-code)
  subscription token (`CLAUDE_CODE_OAUTH_TOKEN`)

The current self-hosted build uses Claude Code for generation; a Claude Code
subscription is required.

```bash
git clone https://github.com/matrix-42/Prelude.git
cd Prelude

export CLAUDE_CODE_OAUTH_TOKEN=<your-token>
docker compose up -d --build
```

Open [http://localhost:3000](http://localhost:3000), add a repository, and
select **Generate Context**.

Private GitHub, GitLab, and Bitbucket repositories can be connected during
onboarding. Credentials are encrypted at rest and injected into Git only for
the operation that needs them.

> Prelude currently uses Claude Code as its generation runtime. Large builds
> are intentionally deep and can run for hours; jobs resume from completed
> pages after restarts or quota resets.

## Built for real codebases

- **Branch and folder scoped** — keep release lines and team-owned subtrees from
  bleeding into one another.
- **Source-verifiable** — context points agents back to concrete files and
  lines; source always wins when context and code disagree.
- **Resumable by design** — durable page and round checkpoints avoid repeating
  finished work.
- **Self-hosted** — the UI, generation workers, schedules, and durable context
  run under your control.
- **Observable** — activity, delivery, questions, corrections, and context use
  are visible to operators.

## Development

```bash
make test-api
make test-e2e-fast
npm run typecheck
```

See [`CLAUDE.md`](CLAUDE.md) for the complete development and validation
workflow.

## License

Prelude is available under the [MIT License](LICENSE).

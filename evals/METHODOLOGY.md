# Evals Methodology — v2 (2026-07-19)

The benchmark advances together with the product — it is not pinned to a
protected historical baseline. `methodology_version` marks a comparison era:
results are comparable only within a version, and changing measurement
SEMANTICS bumps it. (Old run capsules are kept as historical evidence, not as
a guardrail number the harness must reproduce.)

## 0. Run method per category (canonical, derived, LOCKED)

The run method is a **function of the category**, not a hand-set knob. A study
config declares only `study.type`; `mode`, `protocol`, cap policy, and `arms`
are DERIVED from the category and LOCKED — `validate_study` rejects any config
value that contradicts the category's profile (source of truth:
`CATEGORY_RUN_PROFILE` in `prelude_bench/config.py`).

There are THREE categories (`--category`). "Diversity" is NOT a distinct
category — it is `activation` run over a phrasing-diversity bank, with a
per-factor breakdown via `scripts/diversity_report.py` (`type: diversity`
still loads as a deprecated alias of `activation`).

| category | run method | cap | stream-kill | arms | measures |
|---|---|---|---|---|---|
| activation | stream-kill | safety cap | yes | skill | ACTIVATED (diversity bank → phrasing robustness) |
| effectiveness | full (uncapped) | none | no | skill | ROUTED + ANSWER_OK |
| differential | full (uncapped) | none | no | skill, noskill | value vs source-alone |

- **stream-kill** = terminate the run the instant the native `Skill(prelude)`
  tool_use appears — the cheap, correct way to measure activation (≈6s, tens of
  KB vs hundreds of KB for a full run). It is the ONLY method for activation;
  the old capped-full run for activation is retired.
- **full (uncapped)** = let the run complete so page routing and the answer
  can be observed. `runs.max_turns_full` must be null for these categories.
- **Two orthogonal axes (see §0b): measurement TIER + operational LIMIT.**
- The resolved profile enters the run **fingerprint + manifest**, so changing
  the category→method mapping in code correctly invalidates stale run dirs.
- Escape hatch (never canonical): `run.py --debug-profile full` runs an
  activation bank uncapped for inspection. It is marked `canonical: false`,
  gets a distinct fingerprint + run-id suffix, and can never be a headline.

## 0b. Tier (measurement) vs --limit (operational) — never conflate

Two DIFFERENT axes (industry norm; cf. Inspect/lm-eval `--limit` "testing only"):
- **`--tier` = measurement scope.** `full` (default, all questions) = authoritative
  (publishable if all other checks pass). `smoke` = the frozen tripwire SUBSET
  (`tier: smoke` tag) = indicative, comparable, but **never a headline**. (`all` is a
  deprecated alias of `full`.)
- **`--limit N` = operational cap.** Runs the first N DATA POINTS (a data point is one
  `(qid, rep)` unit with ALL its arms kept together — for differential the
  `(skill, noskill)` PAIR is ONE point = 2 cells, never split) to check the harness runs
  end-to-end (plumbing/debug). A `--limit` run is **never a measurement, never publishable**.
- **Publishable = full tier AND no --limit AND** canonical + source-aligned + clean harness
  + complete coverage (by cell identity) + `bracket_valid` true. Every analyzer uses the
  one shared gate; smoke / --limit / incomplete runs render a NON-PUBLISHABLE banner.

## v2 changes (vs the 2026-07-19 morning era)

- **Consultation counting changed (BREAKING for consultation metrics).**
  v1 counted only Read-tool page reads. v2 counts content reads via shell
  (`cat`/`head`/`sed`/… incl. `$VAR`-path forms) as OBSERVED reads, and
  `use --page` self-reports SEPARATELY as REPORTED. `wiki_consulted` =
  observed OR reported. v1 consultation numbers are NOT comparable to v2.
  Activation numbers are unaffected (v1 activation capsules stay valid).
- **ROUTED split**: `ROUTED_observed` (target page content actually read;
  PRIMARY) vs `ROUTED_reported` (self-report; corroborating only). See the
  Phase-2 preregistration (evals/local/decisions/phase2-prereg.md).
- **Study types**: activation | effectiveness | differential (diversity = an
  activation variant, see §0) — one shared spine (config → plan → run → superset
  trace extraction → capsule); per-type banks and report renderer. Never blended.
- **Run method is a function of the category, derived and LOCKED** — see §0.
  A config declares only `study.type`; it does NOT choose the run method.
- **Tiering**: every bank question carries `tier: smoke|full`, smoke ⊂ full,
  smoke preregistered; smoke runs first, full backfills when budget allows;
  tiers are reported separately (smoke = indicative tripwire, full =
  authoritative). See evals/local/decisions/tiering.md.
- **Cell identity** is (qid, rep, arm); judgments are separate artifacts
  joined by that identity (schemas/judgment.schema.yaml).

## 1. What is measured: the per-run funnel

Every natural run is scored on every applicable layer; a failure is
attributed to the FIRST broken layer.

```
eligible question
  → ACTIVATED        the skill lifecycle started (prelude.sh invoked)
  → CONSULTED        ≥1 wiki page actually read from the skill cache
  → ROUTED           ≥1 of the question's gold pages read (phase 2)
  → ANSWER OK        MUST-fact recall / hallucination claims (phase 2)
  → efficiency       duration, tokens, tool mix (median + P95)
```

Primary end-to-end metric (phase 2+): verified answer success.
Guardrail metrics: false-activation rate (on negatives), hallucination rate.
No weighted composite score is ever reported.

## 2. Question banks (frozen, versioned)

- `core` — 20 realistic developer asks (short, task-mixed, zh/en), stratified:
  extend/change tasks · impact/reverse-reference · locate/how-works ·
  lookup-tasks. Sourced from the style profile of 64 real production
  questions. Frozen as bank version `core-v1`; later growth: 75 % frozen
  anchor + 25 % rotation.
- `activation-probes` — 8–10 intents × 3–4 phrasings each (verbatim question /
  task phrasing / zh / en). Measures trigger robustness separately from
  topic mix. Pass/fail per run is ACTIVATED only — no answer scoring.
- `negatives` — questions a developer would ask in the repo that should NOT
  need the wiki (generic programming/tooling). Measures false-activation.
- `diagnostics` — absent-tech / false-premise traps. Reported as x/N,
  never folded into headline numbers.

Banks live in `evals/local/banks/` (they name proprietary code); the
schema and an example bank are committed.

## 3. Protocol

- Fresh `HOME` per run (template-cloned, deleted after); pinned full model id;
  `--no-session-persistence --strict-mcp-config`; env stripped of
  CLAUDECODE/session vars; `PRELUDE_ANALYTICS_ENABLED=0` injected.
- The prompt is ONLY the question — the skill is never mentioned; discovery
  is part of the measurement.
- Repetitions: default 2 per cell (3 for probe cells); **per-run scoring**,
  never pooled across attempts. Paired within-question deltas for any
  comparison; medians + P95 for efficiency.
- Activation-phase runs are capped (`--max-turns`, default 10): the
  activation decision happens in the first few turns; capping cuts cost.
  Capped runs are marked `capped: true` and excluded from answer-quality
  metrics.
- Arm order deterministic from the plan seed. Rate-limit pauses: the runner
  reads the CLI's rate_limit_event, sleeps to `resetsAt` + margin, resumes;
  completed cells are never re-run (idempotent resume).
- Target host: local Prelude instance only (allowlist-enforced). The wiki
  revision is bracketed ONCE per run (`wiki_revision_at_start` at manifest
  write, `wiki_revision_at_end` after the last cell); if the two differ the
  whole run's headline is invalidated (`bracket_valid` false).

## 4. Honest-scale statement

With ~20 core questions and 2–3 reps, binary metrics carry roughly a
±20-percentage-point resolution. This suite detects LARGE effects (e.g.
activation 40 % → 80 %); it cannot support claims about single-digit
differences. Industrial reference points (±5 pp needs ~400 independent
questions) are acknowledged; the bank is intended to grow.

## 5. Comparison rules

- Longitudinal: same frozen bank + same methodology version, capsule vs
  capsule (each capsule records skill hash + wiki revision + model).
- Baseline arm: `no-skill` (skill directory absent) — the differential
  category's second arm. Server state is untouched (arms differ only in
  whether the skill dir is present in the agent's home). A `faq-off` arm was
  removed: the shipped skill embeds FAQ, so no run profile can produce it.
- No cross-host A/B: retired 2026-07-19.

## 6. Judging (phase 2)

Blinded packets (per-question label swap), two independent judges
(codex + Claude) with read access to the ground-truth checkout, per-claim
source verification, disagreement reconciliation against source with
committed prompts. Answer keys are source-first (written from the repo,
not from wiki pages), with weighted MUST/NICE facts and per-fact evidence.

## 7. Known measurement caveats (learned the hard way)

- Script-invocation counts are NOT a utilization signal (the skill's
  lifecycle reporting inflates them by design). Use wiki-page reads.
- Detect FAQ page reads by path (`prelude-faq/<slug>.md`), not basename.
- Judge LLMs anchored to an answer key over-flag true claims as false;
  reconciliation must check source, not the key.
- Truncated grep evidence (`| head`) has produced a false negative before;
  verification commands in keys/judgments must not truncate.

## 8. Accepted limitations (v1, reviewed)

- The OAuth token is inherited by the CLI's tool subprocesses (inherent to
  how the CLI authenticates); mitigations are the allowlisted child env and
  exact-secret stream redaction of every stored byte.
- Wiki-page CONTENT consultation is observed via successful `Read` AND Bash
  `cat` calls; pure search/listing (`grep`/`rg`/`ls`/`find`/`head`) does NOT
  count as a page-content read but IS recorded as a `source_read` event, as are
  `Grep`/`Glob`. Any residual undercount is same-direction across both arms.
- Coverage gating reconciles by **cell identity** (qid, rep, arm) against the
  plan — a run is publishable only when every planned cell has an `ok` record,
  not merely when counts match. Run-directory locking is still not implemented
  (single-operator harness).
- Frozen banks are enforced via the study fingerprint (bank sha256 baked
  into resume identity), not a separate freeze registry.
- Activation counts intent-to-invoke (a failed skill-script execution still
  proves the model reached for the skill); lifecycle[] lists only
  SUCCESSFUL executions.

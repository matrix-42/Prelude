# Prelude Evals

A reproducible, config-driven evaluation harness for the Prelude skill + wiki.
It answers three questions, longitudinally across skill/wiki versions:

1. **Activation** — does the skill trigger reliably when a developer asks a
   repo question (and stay quiet when they don't)?
2. **Effectiveness** — when it triggers, does the wiki/FAQ actually improve
   answer quality versus a no-skill baseline?
3. **Regression** — do these hold as the skill and generation evolve?

Design notes and the frozen measurement methodology live in
[METHODOLOGY.md](METHODOLOGY.md). Read it before changing anything here —
the methodology is versioned and results are only comparable within a
methodology version.

## Layout

```
evals/
├── README.md                 this file
├── METHODOLOGY.md            frozen methodology (metrics, protocol, caveats)
├── configs/                  category presets (default/effectiveness/differential/diversity)
├── schemas/                  JSON-schema-ish contracts for config, banks, manifest, records
├── scripts/                  validate.py · run.py · analyze.py · diversity_report.py
├── prelude_bench/            implementation (pure stdlib python3)
└── results/<study-id>/       reviewed, DESENSITIZED result capsules — created when the
                              first capsule is committed (phase-2 judge prompts + self-check
                              fixtures land the same way, when that work is built)

evals/local/                  gitignored — everything sensitive or bulky
├── banks/                    real question banks + answer keys
├── local.yaml                machine config: worktree paths, host URL
└── runs/<run-id>/            raw artifacts (traces, metrics, judgments)
```

## Commands — the everyday path

Run from a checkout of the TARGET repo (the code the wiki was generated from).
Everything else auto-resolves; you author only your questions file.

```bash
# run one category on your questions (one command)
python3 evals/scripts/run.py --category effectiveness --questions evals/local/banks/mine.yaml
python3 evals/scripts/analyze.py evals/local/runs/<run-id-that-run-printed>   # -> analysis/REPORT.md
```

Auto-resolved (each has a CLI override, and an optional `evals/local/local.yaml`):
- **skill zip** — downloaded from the local instance for the resolved wiki and cached
  by content-sha (`--skill-zip` to pin a frozen zip).
- **token** — `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` from the env, else
  `--env-file`, else the repo's `.env.local` (never on argv or in any artifact).
- **wiki key + worktree** — from the target repo's git remote/branch + the instance
  catalog; a non-unique match requires `--wiki-key` (`--worktree` to point elsewhere).
- **host** — `http://localhost:3000` (`--host`). Allowlist-enforced: local only.

`run.py` FAILS CLOSED if the worktree isn't the wiki's generated commit (or is dirty);
`--allow-source-drift` proceeds but marks the run **non-publishable**. `--debug-profile
full` runs an activation bank uncapped (also non-publishable).

## Categories & the frozen path

`--category` picks the run method (derived + locked, see METHODOLOGY §0):

| category | run method | analyze.py emits |
|---|---|---|
| `activation` | stream-kill (cheap) | activation report |
| `effectiveness` | full, uncapped | routing report |
| `differential` | full, uncapped, skill vs no-skill arms | per-arm efficiency (paired) |

(`diversity` = `activation` over a phrasing-diversity bank + `scripts/diversity_report.py`.)

Answer-quality (`ANSWER_OK`, the value verdict) for effectiveness/differential is a
separate **dual-judge overlay**, deliberately NOT auto-scored by the harness.

**Frozen/advanced path** — a preset config verbatim (mutually exclusive with
`--category`): `python3 evals/scripts/run.py --study evals/configs/effectiveness.yaml`.
`validate.py --study <cfg>` is the zero-LLM self-check. Banks live gitignored under
`evals/local/banks/` (`schemas/bank.schema.yaml` + `examples/activation-bank.example.yaml`).
- Inspect an activation bank UNCAPPED for debugging with
  `run.py --study evals/configs/default.yaml --debug-profile full` — the run is
  marked non-canonical and can never be a headline.

## Run levels — `--tier` and `--limit`

Two independent, optional knobs:

- `--tier full` (default) runs every bank question — the authoritative measurement.
  `--tier smoke` runs only the questions tagged `tier: smoke`, a quick tripwire subset;
  a smoke number is indicative, never a headline.
- `--limit N` runs only the first N **data points** — cheap plumbing/debug. A data point
  is one question run once; for `differential` the skill + no-skill **pair** counts as ONE
  point, so `--limit 1` there runs 2 cells. A limited run is never a headline number.

## When is a result quotable?

`analyze.py` labels each run's headline number trustworthy or not — it's just a "can I
quote this number?" flag; **nothing is published anywhere.** A number is quotable only if
the run was full-tier, un-limited, canonical (not `--debug-profile`), on a clean tree
checked out at the wiki's generated commit, completed every planned cell, and the wiki
didn't change mid-run. Otherwise the report prints a **NON-PUBLISHABLE** banner listing
why, so a smoke / limited / debug / source-drifted / incomplete run can't be mistaken for
the real result. The verdict is recorded in each run's `manifest.json`.

## Hard rules (enforced by the harness)

- **Local instance only.** The target host must match the allowlist in the
  study config; `validate`/`run` refuse anything else. Never point this at
  production: analytics can be disabled client-side, but conflict reporting
  cannot, and benchmark agents file real conflict reports.
- **No usage/FAQ pollution.** Every run injects `PRELUDE_ANALYTICS_ENABLED=0`
  (the skill's built-in kill switch; env beats config.env), so no interaction
  telemetry is recorded and no test question can ever become a FAQ.
- **No CI.** Nothing under `evals/` runs in the release gate or any CI. The
  only entry points are the manual commands above. `validate` is the
  zero-token self-check.
- **Raw results never committed.** Only reviewed, desensitized capsules
  (manifest + summary + REPORT) may be committed under `evals/results/`,
  and committing remains a human decision.
- **Provenance or it didn't happen.** Every run writes a manifest recording
  harness git SHA, target-repo SHA, resolved model, CLI version, wiki
  revision, skill package hash, bank/key hashes and the plan seed.

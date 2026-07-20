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
├── configs/default.yaml      reproducible defaults (model, reps, phases)
├── schemas/                  JSON-schema-ish validation for config + banks
├── prompts/                  judge / reconciliation prompts (phase 2)
├── fixtures/                 sanitized stream-json traces for self-checks
├── scripts/                  validate.py · run.py · analyze.py
├── prelude_bench/            implementation (pure stdlib python3)
└── results/<study-id>/       reviewed, DESENSITIZED result capsules (committed)

evals/local/                  gitignored — everything sensitive or bulky
├── banks/                    real question banks + answer keys
├── local.yaml                machine config: worktree paths, host URL
└── runs/<run-id>/            raw artifacts (traces, metrics, judgments)
```

## Commands

```bash
# 0. one-time machine setup: copy + edit the local config
cp evals/configs/local.example.yaml evals/local/local.yaml

# 1. validate config + banks + environment, print the execution plan (no LLM)
python3 evals/scripts/validate.py --study evals/configs/default.yaml

# 2. run a study (talks to the LOCAL Prelude instance only; resumable)
python3 evals/scripts/run.py --study evals/configs/default.yaml

# 3. analyze a finished (or partial) run into report + summary
python3 evals/scripts/analyze.py evals/local/runs/<run-id>
```

## Running the whole benchmark (four categories)

Each category is its own committed study config; the RUN METHOD is derived from
the category and locked (see METHODOLOGY §0 — you never set it). After checkout,
drop your question banks under `evals/local/banks/` (gitignored; they name your
repo — see `schemas/bank.schema.yaml` + `examples/activation-bank.example.yaml`),
point each config's `banks[].path` at them, then run each category:

```bash
for cat in default diversity effectiveness differential; do          # default = activation
  python3 evals/scripts/validate.py --study evals/configs/$cat.yaml   # zero-LLM check
  python3 evals/scripts/run.py      --study evals/configs/$cat.yaml   # resumable; stops cleanly on rate limit
  python3 evals/scripts/analyze.py  evals/local/runs/<that-run-id>    # per-category REPORT
done
```

- **activation / diversity** run via stream-kill (cheap); `analyze.py` emits the
  activation report directly.
- **effectiveness / differential** run uncapped; `analyze.py` emits the
  mechanical report (routing / per-arm efficiency). Answer-quality grading
  (`ANSWER_OK`, the value verdict) is a separate **dual-judge overlay** that
  reads the run's answers into `judgments/` — it is deliberately NOT auto-scored
  by the harness. The consolidated cross-category summary is assembled from the
  four per-category reports.
- Inspect an activation bank UNCAPPED for debugging with
  `run.py --study evals/configs/default.yaml --debug-profile full` — the run is
  marked non-canonical and can never be a headline.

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

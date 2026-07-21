"""Expand a study config + banks into a deterministic execution plan.

The plan is computed BEFORE any token is spent and stored in the run dir;
resume re-derives the same plan (same seed) and skips completed cells.

Pluggability (framework cross-check, 2026-07-19): banks are declared per
study and built by per-kind BUILDERS; every non-identity question attribute
rides in Cell.meta; cell identity is (qid, rep, arm). Legacy activation
studies (map-shaped banks config) produce byte-identical plans.
"""
from __future__ import annotations

import random
from collections import OrderedDict
from dataclasses import dataclass, asdict, field
from typing import Any, Callable

from .config import Study, BankSpec, load_yaml


@dataclass(frozen=True)
class Cell:
    qid: str          # e.g. core:A1 | probe:P2b | neg:N3 | eff:S1
    text: str
    rep: int
    capped: bool
    expect_activation: bool  # False only for negatives
    stratum: str
    # --- generic extension fields (defaults keep legacy records/plans valid)
    meta: dict[str, Any] = field(default_factory=dict, compare=False)
    arm: str = "skill"           # skill | noskill
    protocol: str = "activation"  # activation (capped/killable) | full (uncapped)

    @property
    def identity(self) -> tuple:
        return (self.qid, self.rep, self.arm)


def _meta_of(q: dict, spec: BankSpec) -> dict:
    """Everything on the question except id/text rides along as meta."""
    m = {k: v for k, v in q.items() if k not in ("id", "text")}
    m["bank_id"] = spec.id   # FORCED: a question cannot override its bank binding
    return m                  # (arm derivation keys on bank_id; setdefault let it bypass)


def _capped(spec: BankSpec) -> bool:
    return spec.protocol == "activation"


def build_core(spec: BankSpec, bank: dict) -> list[Cell]:
    out = []
    for q in bank["questions"]:
        for rep in range(1, spec.reps + 1):
            out.append(Cell(f"core:{q['id']}", q["text"], rep, _capped(spec), True,
                            q.get("stratum", "?"), _meta_of(q, spec),
                            protocol=spec.protocol))
    return out


def build_probes(spec: BankSpec, bank: dict) -> list[Cell]:
    out = []
    for intent in bank["intents"]:
        for ph in intent["phrasings"]:
            meta = {k: v for k, v in intent.items() if k not in ("phrasings", "id")}
            meta["intent"] = intent.get("id")
            meta.update(_meta_of(ph, spec))
            for rep in range(1, spec.reps + 1):
                out.append(Cell(f"probe:{ph['id']}", ph["text"], rep, _capped(spec), True,
                                "probe", meta, protocol=spec.protocol))
    return out


def build_negatives(spec: BankSpec, bank: dict) -> list[Cell]:
    out = []
    for q in bank["questions"]:
        for rep in range(1, spec.reps + 1):
            out.append(Cell(f"neg:{q['id']}", q["text"], rep, _capped(spec), False,
                            "negative", _meta_of(q, spec), protocol=spec.protocol))
    # diagnostics ride with the negatives bank; non-activation phases only
    # (handled by build_plan's phase check via spec kind below)
    return out


def build_diagnostics(spec: BankSpec, bank: dict) -> list[Cell]:
    out = []
    for q in bank.get("diagnostics", []):
        for rep in range(1, spec.reps + 1):
            out.append(Cell(f"diag:{q['id']}", q["text"], rep, False, True,
                            "trap", _meta_of(q, spec), protocol=spec.protocol))
    return out


def build_questions(spec: BankSpec, bank: dict) -> list[Cell]:
    """Generic builder: flat `questions:` list with arbitrary metadata
    (gold_pages, target_page, must_facts, label, tier, ...) -> meta."""
    out = []
    prefix = bank.get("prefix", spec.id)
    for q in bank["questions"]:
        for rep in range(1, spec.reps + 1):
            out.append(Cell(f"{prefix}:{q['id']}", q["text"], rep, _capped(spec),
                            bool(q.get("expect_activation", True)),
                            q.get("stratum", spec.id), _meta_of(q, spec),
                            protocol=spec.protocol))
    return out


BUILDERS: dict[str, Callable[[BankSpec, dict], list[Cell]]] = {
    "core": build_core,
    "activation_probes": build_probes,
    "negatives": build_negatives,
    "diagnostics": build_diagnostics,
    "questions": build_questions,
}


def _tier_filter(cells: list[Cell], tier: str) -> list[Cell]:
    """smoke ⊂ full: tier=smoke runs only questions tagged smoke; tier=full
    (or all) runs everything. Questions without a tier tag count as full."""
    if tier == "smoke":
        return [c for c in cells if c.meta.get("tier") == "smoke"]
    return cells


def build_plan(study: Study, phase: str | None = None) -> list[Cell]:
    runs = study.raw["runs"]
    # dispatch on the canonical category (study.type), not raw study.phase —
    # study_type resolves type-or-legacy-phase and never KeyErrors. (CR: type/phase)
    phase = phase or study.study_type
    cells: list[Cell] = []

    for spec in study.bank_specs():
        bank = load_yaml(spec.path)
        builder = BUILDERS.get(spec.kind)
        if builder is None:
            raise SystemExit(f"unknown bank kind {spec.kind!r} (bank {spec.id})")
        # capping/protocol come from the category profile via _capped(spec); NO
        # legacy per-phase re-capping — that would override a debug_profile that
        # deliberately runs an activation bank uncapped.
        cells.extend(builder(spec, bank))
        if spec.kind == "negatives" and phase != "activation":
            cells.extend(build_diagnostics(spec, bank))

    # CR-203: expand across declared arms (identity = qid, rep, arm)
    expanded: list[Cell] = []
    by_bank_arms = {spec.id: spec.arms for spec in study.bank_specs()}
    for c in cells:
        arms = by_bank_arms.get(c.meta.get("bank_id"), ("skill",))
        for arm in arms:
            expanded.append(c if arm == "skill" else
                            Cell(c.qid, c.text, c.rep, c.capped, c.expect_activation,
                                 c.stratum, c.meta, arm, c.protocol))
    cells = expanded

    cells = _tier_filter(cells, study.tier)
    # CR-207: tier filtering must never silently produce a degenerate plan
    if not cells:
        raise SystemExit(f"tier={study.tier!r} produced an EMPTY plan — "
                         "tag bank questions with tier: smoke or run tier: full")
    if study.tier == "smoke":
        if not any(not c.expect_activation for c in cells) and \
                any(s.kind == "negatives" for s in study.bank_specs()):
            raise SystemExit("smoke tier lost ALL negatives/guardrail cells — "
                             "tag at least one negative with tier: smoke")
    rng = random.Random(int(runs["seed"]))
    # Operational --limit: keep the FIRST N DATA POINTS after a deterministic shuffle.
    # A data point is a (qid, rep) UNIT with ALL its arms kept together — for
    # differential that is the (skill, noskill) PAIR, which is one point (equivalent to
    # one activation cell), never two. Truncating the flat arm-expanded list would split
    # a pair (orphaning an arm, breaking the paired delta) and miscount arms as points.
    # A limited run is plumbing/debug, never a measurement (non-publishable downstream).
    lim = runs.get("limit")
    if lim is not None:
        units: "OrderedDict[tuple, list[Cell]]" = OrderedDict()
        for c in cells:
            units.setdefault((c.qid, c.rep), []).append(c)
        keys = list(units.keys())
        rng.shuffle(keys)
        keys = keys[:int(lim)]
        if not keys:
            raise SystemExit("runs.limit produced an EMPTY plan")
        cells = [c for k in keys for c in units[k]]   # arms of a selected unit stay together
    else:
        rng.shuffle(cells)
    return cells


def plan_summary(cells: list[Cell]) -> dict:
    by = {}
    for c in cells:
        k = c.qid.split(":")[0]
        by[k] = by.get(k, 0) + 1
    # Report BOTH units explicitly so the reader never confuses them: `data_points`
    # is the --limit unit (distinct (qid, rep), arms grouped); `cells` is arm-level
    # executions (differential = 2 cells per data point). `total` is a legacy alias
    # of `cells`. by_kind/capped are arm-level.
    return {"data_points": len({(c.qid, c.rep) for c in cells}),
            "cells": len(cells),
            "total": len(cells),
            "by_kind": by,
            "capped": sum(1 for c in cells if c.capped)}


def plan_dicts(cells: list[Cell]) -> list[dict]:
    return [asdict(c) for c in cells]

"""Effort sweep (Q19, D7).

Runs a base variant at each effort level for the analyze and verify stages and
reports recall, precision, and cost per level. The recommended level is the
cheapest one whose recall and precision are within the noise (95% CI lower
bound) of the best level. The sweep re-runs when the models behind the variant
change: `needs_rerun` compares the stored fingerprint of the model names.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from areview.evaluation import harness
from areview.evaluation.dataset import DatasetRecord
from areview.experiments.compare import Reviewer
from areview.experiments.variants import EFFORT_LEVELS, STAGES, Variant

SWEPT_STAGES = ("analyze", "verify")


def _within_noise(value: float | None, best: dict[str, Any], metric: str) -> bool:
    if best[metric] is None:
        return True  # nothing to be close to (e.g. no findings at any level)
    if value is None:
        return False
    ci = best.get(f"{metric}_ci95")
    floor = ci[0] if ci else best[metric]
    return bool(value >= floor)


def sweep(
    records: list[DatasetRecord],
    base: Variant,
    reviewer_for: Callable[[Variant], Reviewer],
    levels: Sequence[str] = EFFORT_LEVELS,
    stages: Sequence[str] = SWEPT_STAGES,
    runs: int = 3,
    split: str | None = "test",
    include_unaudited: bool = False,
) -> dict[str, Any]:
    bad = [lv for lv in levels if lv not in EFFORT_LEVELS]
    if bad or not levels or len(set(levels)) != len(levels):
        raise ValueError(f"use one or more distinct effort levels from {EFFORT_LEVELS}")
    if not stages or set(stages) - set(STAGES) or len(set(stages)) != len(stages):
        raise ValueError(f"use one or more distinct stages from {STAGES}")
    if runs < 1:
        raise ValueError("sweep needs at least one run per record")
    if base.mode != "agent":
        raise ValueError("the effort sweep needs an agent-mode variant")
    if not any(
        (split is None or record.split == split)
        and (include_unaudited or record.audited)
        and record.known_bugs
        for record in records
    ):
        raise ValueError("the effort sweep needs known bugs in the selected dataset split")
    rows: list[dict[str, Any]] = []
    for level in levels:
        variant = base.with_effort(**{s: level for s in stages})
        r = harness.evaluate(
            records,
            reviewer_for(variant),
            runs=runs,
            split=split,
            include_unaudited=include_unaudited,
        )
        rows.append(
            {
                "level": level,
                "recall": r["recall"],
                "recall_ci95": r["recall_ci95"],
                "precision": r["precision"],
                "precision_ci95": r["precision_ci95"],
                "stability": r["stability"],
                "incomplete_runs": r["incomplete_runs"],
                "mean_usd_per_review": r["mean_usd_per_review"],
                "mean_tokens_per_review": r["mean_tokens_per_review"],
            }
        )

    eligible = [row for row in rows if not row["incomplete_runs"]]
    # Pick one unit for the entire sweep so prices are comparable across levels.
    cost_key, unit = "mean_usd_per_review", "usd"
    if any(row[cost_key] is None for row in eligible):
        cost_key, unit = "mean_tokens_per_review", "tokens"
    for row in rows:
        row["cost"] = row[cost_key]

    def rank(row: dict[str, Any]) -> tuple[float, float, float]:
        cost = row["cost"]
        return (
            row["recall"] or 0.0,
            row["precision"] or 0.0,
            -cost if cost is not None else -float("inf"),
        )

    best = max(eligible, key=rank, default=None)
    adequate = [
        row
        for row in eligible
        if best is not None
        and _within_noise(row["recall"], best, "recall")
        and _within_noise(row["precision"], best, "precision")
    ]
    order = {lv: i for i, lv in enumerate(EFFORT_LEVELS)}
    cheapest = (
        min(adequate, key=lambda row: (row["cost"], order[row["level"]]))
        if adequate and all(row["cost"] is not None for row in adequate)
        else None
    )
    adequate_levels = {row["level"] for row in adequate}
    for row in rows:
        row["best"] = row is best
        row["adequate"] = row["level"] in adequate_levels
        row["recommended"] = row is cheapest
    return {
        "variant": base.name,
        "fingerprint": base.fingerprint(),
        "models": {
            "cheap": base.cheap_model,
            "frontier": base.frontier_model,
            "verify": base.verify_model or base.frontier_model,
        },
        "stages": list(stages),
        "split": split,
        "runs_per_record": runs,
        "levels": rows,
        "cost_unit": unit,
        "best": best["level"] if best else None,
        "recommended": cheapest["level"] if cheapest else None,
    }


def needs_rerun(state_path: Path, variant: Variant) -> bool:
    """True until a sweep recommends an effort level for the configured models."""
    try:
        stored = json.loads(state_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return True
    return (
        not isinstance(stored, dict)
        or stored.get("fingerprint") != variant.fingerprint()
        or stored.get("recommended") is None
    )


def save(state_path: Path, result: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(result, indent=2) + "\n")


def format_sweep(result: dict[str, Any]) -> str:
    def pct(v: float | None) -> str:
        return "n/a" if v is None else f"{v:.1%}"

    lines = [
        f"variant={result['variant']} stages={','.join(result['stages'])} "
        f"split={result['split'] or 'all'} runs/record={result['runs_per_record']}",
        f"{'level':<8}{'recall':>9}{'precision':>11}{'stability':>11}"
        f"{result['cost_unit']:>12}{'incomplete':>12}  mark",
    ]
    for r in result["levels"]:
        mark = " ".join(
            m
            for m, on in (
                ("best", r["best"]),
                ("within-noise", r["adequate"]),
                ("<- recommended", r["recommended"]),
            )
            if on
        )
        cost = "n/a" if r["cost"] is None else f"{r['cost']:.4g}"
        lines.append(
            f"{r['level']:<8}{pct(r['recall']):>9}{pct(r['precision']):>11}"
            f"{pct(r['stability']):>11}{cost:>12}{r['incomplete_runs']:>12}  {mark}"
        )
    if result["recommended"] is None:
        lines.append("No effort level could be recommended from the completed, costed runs.")
    return "\n".join(lines)

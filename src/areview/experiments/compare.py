"""A/B runner over the eval dataset (plan §11, spec §5.2, D8, D12).

Each variant runs `runs` times per record on the train and test splits. The
first variant is the baseline; every other variant gets:
- the §5.2 keep/revert verdict (`harness.keep_change`), and
- the D12 equal-cost verdict: adopt the winner on recall and stability only
  when its cost is within `cost_tolerance` of the other side.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from areview.agent.review import ReviewRun
from areview.evaluation import harness
from areview.evaluation.dataset import DatasetRecord
from areview.experiments.variants import Variant

SPLITS = ("train", "test")
Reviewer = Callable[[DatasetRecord], ReviewRun]


def evaluate_variant(
    records: list[DatasetRecord],
    reviewer: Reviewer,
    runs: int,
    include_unaudited: bool = False,
    save_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    return {
        split: harness.evaluate(
            records,
            reviewer,
            runs=runs,
            split=split,
            include_unaudited=include_unaudited,
            save_dir=save_dir / split / "runs" if save_dir else None,
        )
        for split in SPLITS
    }


@dataclass(frozen=True)
class Cost:
    a: float | None
    b: float | None
    unit: str  # "usd" | "tokens" | "unavailable"


def costs(
    a: dict[str, Any], b: dict[str, Any], *, a_free: bool = False, b_free: bool = False
) -> Cost:
    """Mean cost per review on comparable units. A side with no model usage (the
    deterministic reviewer) costs 0. USD is used when both sides are priced."""
    for key, unit in (("mean_usd_per_review", "usd"), ("mean_tokens_per_review", "tokens")):
        left = 0.0 if a_free else a.get(key)
        right = 0.0 if b_free else b.get(key)
        if left is not None and right is not None:
            return Cost(float(left), float(right), unit)
    return Cost(None, None, "unavailable")


def within_cost(cost: float, reference: float, tolerance: float) -> bool:
    return cost <= reference * (1 + tolerance) + 1e-12


def _better(x: dict[str, Any], y: dict[str, Any]) -> bool:
    """x beats y on recall, without losing stability (D12)."""
    if x["recall"] is None or y["recall"] is None or x["recall"] <= y["recall"]:
        return False
    sx, sy = x["stability"], y["stability"]
    return sx is not None and sy is not None and sx >= sy


def equal_cost_verdict(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    tolerance: float,
    *,
    baseline_free: bool = False,
    candidate_free: bool = False,
) -> dict[str, Any]:
    """D12 on one split's reports: adopt the winner on recall and stability only
    if it costs no more than `tolerance` above the loser."""
    cost = costs(baseline, candidate, a_free=baseline_free, b_free=candidate_free)
    if _better(candidate, baseline):
        winner, w_cost, l_cost = "candidate", cost.b, cost.a
    elif _better(baseline, candidate):
        winner, w_cost, l_cost = "baseline", cost.a, cost.b
    else:
        return {
            "winner": None,
            "adopt": "baseline",
            "reason": "no winner on recall and stability; keep the baseline",
            "cost_unit": cost.unit,
            "baseline_cost": cost.a,
            "candidate_cost": cost.b,
        }
    if w_cost is None or l_cost is None:
        return {
            "winner": winner,
            "adopt": "baseline",
            "reason": "comparable cost data unavailable",
            "cost_unit": cost.unit,
            "baseline_cost": cost.a,
            "candidate_cost": cost.b,
        }
    equal = within_cost(w_cost, l_cost, tolerance)
    adopt = winner if equal else "baseline"
    reason = (
        f"{winner} wins on recall and stability at equal cost "
        f"({w_cost:.4g} vs {l_cost:.4g} {cost.unit}, tolerance {tolerance:.0%})"
        if equal
        else f"{winner} wins on recall and stability but costs {w_cost:.4g} vs {l_cost:.4g} "
        f"{cost.unit}, over the {tolerance:.0%} tolerance; keep the baseline"
    )
    return {
        "winner": winner,
        "adopt": adopt,
        "reason": reason,
        "cost_unit": cost.unit,
        "baseline_cost": cost.a,
        "candidate_cost": cost.b,
    }


def compare(
    records: list[DatasetRecord],
    variants: list[Variant],
    reviewer_for: Callable[[Variant], Reviewer],
    runs: int = 3,
    cost_tolerance: float = 0.10,
    include_unaudited: bool = False,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    if len(variants) < 2:
        raise ValueError("compare needs at least two variants (the first is the baseline)")
    if runs < 1:
        raise ValueError("compare needs at least one run per record")
    if not math.isfinite(cost_tolerance) or cost_tolerance < 0:
        raise ValueError("cost tolerance must be a finite nonnegative number")
    names = [v.name for v in variants]
    if len(set(names)) != len(names):
        raise ValueError(f"variant names must be unique: {names}")
    reports: dict[str, dict[str, dict[str, Any]]] = {}
    for v in variants:
        vdir = out_dir / v.name if out_dir else None
        reports[v.name] = evaluate_variant(records, reviewer_for(v), runs, include_unaudited, vdir)
        if vdir:
            vdir.mkdir(parents=True, exist_ok=True)
            (vdir / "variant.json").write_text(json.dumps(v.to_dict(), indent=2) + "\n")
            (vdir / "report.json").write_text(json.dumps(reports[v.name], indent=2) + "\n")

    base = variants[0].name
    verdicts: dict[str, dict[str, Any]] = {}
    for v in variants[1:]:
        keep, why = harness.keep_change(reports[base], reports[v.name])
        for split in SPLITS:
            if reports[v.name][split]["incomplete_runs"] > reports[base][split]["incomplete_runs"]:
                why = (
                    f"{why}; {split} incomplete runs increased"
                    if not keep
                    else (f"{split} incomplete runs increased")
                )
                keep = False
        equal_cost = equal_cost_verdict(
            reports[base]["test"],
            reports[v.name]["test"],
            cost_tolerance,
            baseline_free=variants[0].mode == "deterministic",
            candidate_free=v.mode == "deterministic",
        )
        if equal_cost["adopt"] == "candidate" and not keep:
            equal_cost["adopt"] = "baseline"
            equal_cost["reason"] += f"; keep/revert guard: {why}"
        verdicts[v.name] = {
            "keep": keep,
            "keep_reason": why,
            "equal_cost": equal_cost,
        }
    result = {
        "baseline": base,
        "runs_per_record": runs,
        "cost_tolerance": cost_tolerance,
        "summary": {name: _summary(r) for name, r in reports.items()},
        "verdicts": verdicts,
    }
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "comparison.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def _summary(report: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    keys = (
        "records",
        "recall",
        "recall_ci95",
        "precision",
        "precision_ci95",
        "stability",
        "mean_usd_per_review",
        "mean_tokens_per_review",
        "incomplete_runs",
        "total_runs",
    )
    return {split: {k: report[split][k] for k in keys} for split in SPLITS}


def format_comparison(result: dict[str, Any]) -> str:
    def pct(v: float | None) -> str:
        return "n/a" if v is None else f"{v:.1%}"

    def ci(v: list[float] | tuple[float, float] | None) -> str:
        return "" if not v else f" [{v[0]:.0%},{v[1]:.0%}]"

    def cost(s: dict[str, Any]) -> str:
        if s["mean_usd_per_review"] is not None:
            return f"${s['mean_usd_per_review']:.4f}"
        if s["mean_tokens_per_review"] is not None:
            return f"{s['mean_tokens_per_review']:.0f} tok"
        return "-"

    lines = [
        f"baseline={result['baseline']} runs/record={result['runs_per_record']}",
        f"{'variant':<20}{'split':<7}{'recall':<20}{'precision':<20}{'stability':>10}"
        f"{'cost/review':>14}{'incomplete':>12}",
    ]
    for name, by_split in result["summary"].items():
        for split, s in by_split.items():
            lines.append(
                f"{name:<20}{split:<7}{pct(s['recall']) + ci(s['recall_ci95']):<20}"
                f"{pct(s['precision']) + ci(s['precision_ci95']):<20}{pct(s['stability']):>10}"
                f"{cost(s):>14}{str(s['incomplete_runs']) + '/' + str(s['total_runs']):>12}"
            )
    lines.append("")
    for name, v in result["verdicts"].items():
        lines.append(f"{name}: {'KEEP' if v['keep'] else 'REVERT'} ({v['keep_reason']})")
        ec = v["equal_cost"]
        lines.append(f"  D12 equal-cost: adopt {ec['adopt']} ({ec['reason']})")
    return "\n".join(lines)

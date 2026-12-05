"""Eval harness (spec §5.2, D8; plan §4.2).

The primary grader is programmatic: a finding matches a known bug when the file
is equal, the line ranges overlap, and the category is equal. Each record runs
`runs` times so run-to-run stability is reported next to recall (G2).
"""

from __future__ import annotations

import random
import statistics
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from areview.agent.review import ReviewRun
from areview.evaluation.dataset import DatasetRecord, KnownBug
from areview.schema.bugs import Bug, parse_line_range, ranges_overlap
from areview.schema.result import Complete

Reviewer = Callable[[DatasetRecord], ReviewRun]


def matches(bug: Bug, known: KnownBug) -> bool:
    return (
        bug.changed_file == known.changed_file
        and bug.bug_category.value == known.bug_category
        and ranges_overlap(bug.line_range, parse_line_range(known.changed_lines))
    )


@dataclass
class RunScore:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    incomplete: bool = False
    keys: frozenset[tuple[str, str, str]] = frozenset()
    per_category: dict[str, dict[str, int]] = field(default_factory=dict)
    usd: float | None = None
    tokens: int = 0


def score_run(record: DatasetRecord, run: ReviewRun) -> RunScore:
    if not isinstance(run.result, Complete):
        # An incomplete run counts as missing every known bug; it is not a clean review.
        s = RunScore(fn=len(record.known_bugs), incomplete=True)
        for k in record.known_bugs:
            s.per_category.setdefault(k.bug_category, {"tp": 0, "fp": 0, "fn": 0})["fn"] += 1
        return s
    bugs = run.result.report.bugs
    s = RunScore()
    matched_known: set[int] = set()
    for b in bugs:
        cat = s.per_category.setdefault(b.bug_category.value, {"tp": 0, "fp": 0, "fn": 0})
        hit = next(
            (
                i
                for i, k in enumerate(record.known_bugs)
                if i not in matched_known and matches(b, k)
            ),
            None,
        )
        if hit is None:
            s.fp += 1
            cat["fp"] += 1
        else:
            matched_known.add(hit)
            s.tp += 1
            cat["tp"] += 1
    for i, k in enumerate(record.known_bugs):
        if i not in matched_known:
            s.fn += 1
            s.per_category.setdefault(k.bug_category, {"tp": 0, "fp": 0, "fn": 0})["fn"] += 1
    s.keys = frozenset((b.changed_file, b.changed_lines, b.bug_category.value) for b in bugs)
    s.usd = run.usage.get("usd") if run.usage else None
    s.tokens = (
        int(run.usage.get("prompt_tokens", 0) + run.usage.get("completion_tokens", 0))
        if run.usage
        else 0
    )
    return s


def _stability(runs: list[RunScore]) -> float | None:
    """Mean pairwise Jaccard similarity of finding sets across runs of one PR."""
    complete = [r for r in runs if not r.incomplete]
    if len(complete) < 2:
        return None
    sims = []
    for i in range(len(complete)):
        for j in range(i + 1, len(complete)):
            a, b = complete[i].keys, complete[j].keys
            sims.append(1.0 if not a and not b else len(a & b) / len(a | b))
    return statistics.fmean(sims)


def _ratio(n: int, d: int) -> float | None:
    return n / d if d else None


def _bootstrap(
    per_pr: list[tuple[int, int, int]], which: str, iters: int = 2000, seed: int = 7
) -> tuple[float, float] | None:
    """95% CI over PRs for recall or precision, resampling PRs with replacement."""
    if len(per_pr) < 2:
        return None
    rng = random.Random(seed)
    vals: list[float] = []
    for _ in range(iters):
        sample = [per_pr[rng.randrange(len(per_pr))] for _ in per_pr]
        tp = sum(x[0] for x in sample)
        fp = sum(x[1] for x in sample)
        fn = sum(x[2] for x in sample)
        v = _ratio(tp, tp + fn) if which == "recall" else _ratio(tp, tp + fp)
        if v is not None:
            vals.append(v)
    if not vals:
        return None
    vals.sort()
    return vals[int(0.025 * len(vals))], vals[int(0.975 * len(vals)) - 1]


def evaluate(
    records: list[DatasetRecord],
    reviewer: Reviewer,
    runs: int = 3,
    split: str | None = "test",
    include_unaudited: bool = False,
    save_dir: Path | None = None,
) -> dict[str, Any]:
    selected = [
        r
        for r in records
        if (split is None or r.split == split) and (include_unaudited or r.audited)
    ]
    per_record: list[dict[str, Any]] = []
    per_pr_counts: list[tuple[int, int, int]] = []
    cats: dict[str, dict[str, int]] = defaultdict(lambda: {"tp": 0, "fp": 0, "fn": 0})
    totals = {"tp": 0, "fp": 0, "fn": 0, "incomplete": 0, "runs": 0}
    stabilities: list[float] = []
    usd: list[float] = []
    tokens: list[int] = []

    for rec in selected:
        scores: list[RunScore] = []
        for n in range(runs):
            run = reviewer(rec)
            if save_dir is not None:
                run.save(save_dir / rec.pr_id.replace("/", "__") / f"run{n + 1}")
            scores.append(score_run(rec, run))
        tp = sum(s.tp for s in scores)
        fp = sum(s.fp for s in scores)
        fn = sum(s.fn for s in scores)
        per_pr_counts.append((tp, fp, fn))
        for s in scores:
            totals["runs"] += 1
            totals["incomplete"] += int(s.incomplete)
            if s.usd is not None:
                usd.append(s.usd)
            if s.tokens:
                tokens.append(s.tokens)
            for c, v in s.per_category.items():
                for k in ("tp", "fp", "fn"):
                    cats[c][k] += v[k]
        totals["tp"] += tp
        totals["fp"] += fp
        totals["fn"] += fn
        stab = _stability(scores)
        if stab is not None:
            stabilities.append(stab)
        per_record.append(
            {
                "pr_id": rec.pr_id,
                "source": rec.source,
                "known": len(rec.known_bugs),
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "incomplete_runs": sum(s.incomplete for s in scores),
                "stability": stab,
            }
        )

    tp, fp, fn = totals["tp"], totals["fp"], totals["fn"]
    return {
        "split": split,
        "records": len(selected),
        "runs_per_record": runs,
        "recall": _ratio(tp, tp + fn),
        "recall_ci95": _bootstrap(per_pr_counts, "recall"),
        "precision": _ratio(tp, tp + fp),
        "precision_ci95": _bootstrap(per_pr_counts, "precision"),
        "false_positives": fp,
        "incomplete_runs": totals["incomplete"],
        "total_runs": totals["runs"],
        "stability": statistics.fmean(stabilities) if stabilities else None,
        "mean_usd_per_review": statistics.fmean(usd) if usd else None,
        "mean_tokens_per_review": statistics.fmean(tokens) if tokens else None,
        "per_category": {
            c: {
                **v,
                "recall": _ratio(v["tp"], v["tp"] + v["fn"]),
                "precision": _ratio(v["tp"], v["tp"] + v["fp"]),
            }
            for c, v in sorted(cats.items())
        },
        "per_record": per_record,
    }


def format_report(r: dict[str, Any]) -> str:
    def pct(v: float | None) -> str:
        return "n/a" if v is None else f"{v:.1%}"

    def ci(v: tuple[float, float] | None) -> str:
        return "" if not v else f" [{v[0]:.1%}, {v[1]:.1%}]"

    lines = [
        f"split={r['split'] or 'all'} records={r['records']} runs/record={r['runs_per_record']}",
        f"recall     {pct(r['recall'])}{ci(r['recall_ci95'])}",
        f"precision  {pct(r['precision'])}{ci(r['precision_ci95'])}",
        f"false positives {r['false_positives']}   incomplete runs {r['incomplete_runs']}/{r['total_runs']}",
        f"stability  {pct(r['stability'])}",
    ]
    if r["mean_usd_per_review"] is not None:
        lines.append(f"cost/review ${r['mean_usd_per_review']:.4f}")
    if r["mean_tokens_per_review"] is not None:
        lines.append(f"tokens/review {r['mean_tokens_per_review']:.0f}")
    lines.append("")
    lines.append(f"{'category':<24}{'tp':>4}{'fp':>4}{'fn':>4}  recall  precision")
    for c, v in r["per_category"].items():
        lines.append(
            f"{c:<24}{v['tp']:>4}{v['fp']:>4}{v['fn']:>4}  {pct(v['recall']):>6}  {pct(v['precision']):>9}"
        )
    lines.append("")
    lines.append(f"{'record':<40}{'known':>6}{'tp':>4}{'fp':>4}{'fn':>4}  stability")
    for p in r["per_record"]:
        lines.append(
            f"{p['pr_id']:<40}{p['known']:>6}{p['tp']:>4}{p['fp']:>4}{p['fn']:>4}  {pct(p['stability'])}"
        )
    return "\n".join(lines)


def keep_change(
    baseline: dict[str, dict[str, Any]],
    candidate: dict[str, dict[str, Any]],
    metric: str = "recall",
) -> tuple[bool, str]:
    """Keep/revert rule (§5.2 guards): keep only if train and test both improve
    beyond noise (the candidate's test value is above the baseline's CI upper
    bound) and precision does not regress on either split."""
    reasons = []
    for split in ("train", "test"):
        b, c = baseline[split], candidate[split]
        if b[metric] is None or c[metric] is None:
            return False, f"{split}: {metric} unavailable"
        if c[metric] <= b[metric]:
            reasons.append(f"{split} {metric} did not improve ({b[metric]:.3f} -> {c[metric]:.3f})")
        if (
            b["precision"] is not None
            and c["precision"] is not None
            and c["precision"] < b["precision"]
        ):
            reasons.append(
                f"{split} precision regressed ({b['precision']:.3f} -> {c['precision']:.3f})"
            )
    ci_hi = (baseline["test"].get(f"{metric}_ci95") or (None, None))[1]
    if (
        ci_hi is not None
        and candidate["test"][metric] is not None
        and candidate["test"][metric] <= ci_hi
    ):
        reasons.append("test gain is within the baseline's noise (CI)")
    return (not reasons), "; ".join(reasons) or "improves on train and test beyond noise"

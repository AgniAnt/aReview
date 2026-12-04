"""Rollout evidence for posting and filtering (plan §6.2, §7 exit criteria).

Shadow precision: export a sample of unlabelled findings, have a person label each as
fixed, wrong, intentional, or doesnt_matter, import the labels, and report precision
with its interval against the bar the team sets.

Filter holdout: split labelled findings by time. The comment filter may learn only
from findings before the cutoff; it is then replayed, without writing anything, on the
findings after it. The report compares precision with and without the filter.

Neither command changes configuration. Both say when there is too little data.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from areview.feedback import FeedbackConfig
from areview.feedback.embed import Embedder
from areview.feedback.filter import REJECTED, CommentFilter, bug_text
from areview.schema.bugs import Bug
from areview.schema.ledger import Disposition, LedgerEntry, Outcome
from areview.store import Store

HUMAN_PREFIX = "human"
MIN_HOLDOUT = 20


def is_human(source: str | None) -> bool:
    return bool(source) and str(source).split(":", 1)[0] == HUMAN_PREFIX


def wilson(successes: int, total: int, z: float = 1.96) -> tuple[float, float] | None:
    """95% Wilson score interval for a proportion."""
    if total == 0:
        return None
    p = successes / total
    denom = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)


# --- shadow labelling ------------------------------------------------------------


def shadow_sample(store: Store, repo: str, count: int) -> list[dict[str, Any]]:
    """Unlabelled would-be comments, in a stable pseudo-random order."""
    rows = [
        f
        for f in store.findings_for(repo)
        if f.outcome is None and f.disposition == Disposition.POSTED.value
    ]
    rows.sort(key=lambda f: hashlib.sha256(f"{repo}:{f.id}".encode()).hexdigest())
    return [
        {
            "finding_row": f.id,
            "finding_id": f.finding_id,
            "repo": repo,
            "pr": f.pr,
            "head_sha": f.head_sha,
            "posted": f.comment_id is not None,
            "bug": f.entry.bug.model_dump(mode="json"),
            "evidence": f.entry.evidence,
            "outcome": None,
        }
        for f in rows[:count]
    ]


def import_labels(store: Store, repo: str, path: Path, labeler: str) -> int:
    """Record a person's labels. `labeler` must name the human who judged the findings;
    model proposals do not belong here. Rows left with a null outcome are skipped.
    Nothing is written unless every labelled row is valid."""
    if not labeler.strip():
        raise ValueError("--labeler must name the person who labelled these findings")
    known = {f.id: f for f in store.findings_for(repo)}
    updates: list[tuple[int, str]] = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("outcome") is None:
            continue
        found = known.get(int(row["finding_row"]))
        if found is None or found.finding_id != row.get("finding_id"):
            raise ValueError(f"{path}:{n}: no such finding in {repo}")
        updates.append((found.id, Outcome(row["outcome"]).value))
    with store.tx():
        for row_id, outcome in updates:
            store.update_finding(
                row_id, outcome=outcome, outcome_source=f"{HUMAN_PREFIX}:{labeler.strip()}"
            )
    return len(updates)


def shadow_report(store: Store, repo: str, bar: float, min_labelled: int) -> dict[str, Any]:
    """Precision of would-be and posted comments, from human labels only."""
    if not 0 < bar <= 1:
        raise ValueError("the precision bar must be in (0, 1]")
    candidates = [f for f in store.findings_for(repo) if f.disposition == Disposition.POSTED.value]
    sources = {
        int(r["id"]): r["outcome_source"]
        for r in store.query("SELECT id, outcome_source FROM findings WHERE repo=?", (repo,))
    }
    human = [f for f in candidates if f.outcome and is_human(sources.get(f.id))]
    mix = Counter(f.outcome for f in human)
    fixed = mix.get(Outcome.FIXED.value, 0)
    interval = wilson(fixed, len(human))
    if len(human) < min_labelled:
        verdict = f"insufficient data: {len(human)}/{min_labelled} human labels"
        met = False
    else:
        assert interval is not None
        met = interval[0] >= bar
        verdict = (
            f"{'meets' if met else 'does not meet'} the bar: lower bound {interval[0]:.0%} "
            f"against {bar:.0%}"
        )
    return {
        "repo": repo,
        "bar": bar,
        "findings": len(candidates),
        "human_labelled": len(human),
        "machine_labelled_ignored": sum(
            bool(f.outcome) and not is_human(sources.get(f.id)) for f in candidates
        ),
        "outcomes": {o.value: mix.get(o.value, 0) for o in Outcome},
        "precision": round(fixed / len(human), 4) if human else None,
        "precision_ci95": interval,
        "meets_bar": met,
        "verdict": verdict,
    }


# --- filter holdout --------------------------------------------------------------


@dataclass(frozen=True)
class Labelled:
    key: int
    repo: str
    pr: int
    created: float
    outcome: str
    source: str
    bug: Bug


def from_store(store: Store, repo: str) -> list[Labelled]:
    rows = store.query(
        "SELECT id, pr, created, outcome, outcome_source, entry FROM findings "
        "WHERE repo=? AND outcome IS NOT NULL ORDER BY created, id",
        (repo,),
    )
    return [
        Labelled(
            int(r["id"]),
            repo,
            int(r["pr"]),
            float(r["created"]),
            str(r["outcome"]),
            str(r["outcome_source"] or ""),
            LedgerEntry.model_validate_json(r["entry"]).bug,
        )
        for r in rows
    ]


def from_jsonl(path: Path, repo: str) -> list[Labelled]:
    """Rows {pr, created, outcome, outcome_source, bug} (optionally repo)."""
    out = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if row.get("repo", repo) != repo:
                continue
            out.append(
                Labelled(
                    n,
                    repo,
                    int(row["pr"]),
                    float(row["created"]),
                    Outcome(row["outcome"]).value,
                    str(row.get("outcome_source", "")),
                    Bug.model_validate(row["bug"]),
                )
            )
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"{path}:{n}: {e}") from e
    return sorted(out, key=lambda x: (x.created, x.key))


def _precision(rows: Sequence[Labelled]) -> float | None:
    if not rows:
        return None
    return sum(r.outcome == Outcome.FIXED.value for r in rows) / len(rows)


def _delta_interval(
    rows: Sequence[tuple[Labelled, bool]], iters: int = 2000
) -> tuple[float, float] | None:
    """Bootstrap over pull requests of precision(kept) - precision(all)."""
    by_pr: dict[int, list[tuple[Labelled, bool]]] = {}
    for row, dropped in rows:
        by_pr.setdefault(row.pr, []).append((row, dropped))
    groups = list(by_pr.values())
    if len(groups) < 2:
        return None
    rng = random.Random(7)
    deltas = []
    for _ in range(iters):
        sample = [item for group in rng.choices(groups, k=len(groups)) for item in group]
        before = _precision([r for r, _ in sample])
        after = _precision([r for r, dropped in sample if not dropped])
        if before is not None and after is not None:
            deltas.append(after - before)
    if not deltas:
        return None
    deltas.sort()
    return round(deltas[int(0.025 * len(deltas))], 4), round(
        deltas[int(0.975 * len(deltas)) - 1], 4
    )


def holdout(
    rows: Sequence[Labelled],
    embedder: Embedder,
    cfg: FeedbackConfig,
    *,
    split_at: float | None = None,
    fraction: float = 0.3,
    human_only: bool = False,
    min_holdout: int = MIN_HOLDOUT,
) -> dict[str, Any]:
    """Replay the filter on findings after the cutoff, learning only from before it."""
    if split_at is None and not 0 < fraction < 1:
        raise ValueError("holdout fraction must be between 0 and 1")
    usable = sorted(
        (r for r in rows if not human_only or is_human(r.source)),
        key=lambda r: (r.created, r.key),
    )
    if split_at is None and usable:
        split_at = usable[min(len(usable) - 1, int((1 - fraction) * len(usable)))].created
    cutoff = split_at or 0.0
    history = [r for r in usable if r.created < cutoff]
    later = [r for r in usable if r.created >= cutoff]
    active = len(history) >= cfg.min_labelled

    dropped: list[bool] = [False] * len(later)
    if active and later:
        judge = CommentFilter(Store(":memory:"), embedder, replace(cfg, filter_enabled=True))
        indexed = [h for h in history if h.outcome in REJECTED or h.outcome == Outcome.FIXED.value]
        vectors = embedder.embed([bug_text(h.bug) for h in indexed]) if indexed else []
        past = [(h.key, h.outcome, v) for h, v in zip(indexed, vectors, strict=True)]
        for i, vector in enumerate(embedder.embed([bug_text(r.bug) for r in later])):
            dropped[i] = judge.decide(later[i].bug, vector, past).drop

    paired = list(zip(later, dropped, strict=True))
    kept = [r for r, gone in paired if not gone]
    gone = [r for r, was in paired if was]
    before, after = _precision(later), _precision(kept)
    interval = _delta_interval(paired)
    fixed_lost = sum(r.outcome == Outcome.FIXED.value for r in gone)
    if not active:
        verdict = (
            f"insufficient data: {len(history)}/{cfg.min_labelled} labels before the cutoff "
            "(the filter stays in cold start)"
        )
    elif len(later) < min_holdout:
        verdict = f"insufficient data: {len(later)}/{min_holdout} labels in the holdout"
    elif not gone:
        verdict = "no measured change: the filter dropped nothing in the holdout"
    elif interval is not None and interval[0] > 0:
        verdict = f"precision improved; the filter also dropped {fixed_lost} fixed finding(s)"
    else:
        verdict = "no measured improvement beyond noise"
    return {
        "embedder": embedder.name,
        "threshold": cfg.filter_threshold,
        "min_similar": cfg.filter_min_similar,
        "human_only": human_only,
        "cutoff": cutoff,
        "history": len(history),
        "holdout": len(later),
        "holdout_prs": len({r.pr for r in later}),
        "holdout_outcomes": dict(Counter(r.outcome for r in later)),
        "label_sources": dict(Counter(r.source.split(":", 1)[0] or "unknown" for r in usable)),
        "dropped": len(gone),
        "dropped_outcomes": dict(Counter(r.outcome for r in gone)),
        "fixed_lost": fixed_lost,
        "precision_without_filter": None if before is None else round(before, 4),
        "precision_with_filter": None if after is None else round(after, 4),
        "precision_delta_ci95": interval,
        "verdict": verdict,
    }

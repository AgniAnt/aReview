"""Circuit breaker (spec D2, §12 Q23): tighten bands when reverts or incidents rise.

Rate = (reverts + incidents) / merged PRs over a trailing window, per repo.
Above the threshold every band moves up one level (Low -> Medium -> High).
With no merges in the window, any revert or incident trips it (start strict).

Counts come from any `CountsSource`; `StoreCounts` is the built-in one, backed
by the `risk_events` table (fed by `areview risk event`).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from areview.risk import RiskConfig
from areview.store import Store

EVENT_KINDS = ("revert", "incident", "merge")

DDL = [
    """
    CREATE TABLE IF NOT EXISTS risk_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('revert', 'incident', 'merge')),
        ref TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS risk_events_repo ON risk_events(repo, at)",
]


@dataclass(frozen=True)
class BreakerCounts:
    reverts: int
    incidents: int
    merged: int


@dataclass(frozen=True)
class BreakerDecision:
    tripped: bool
    rate: float
    counts: BreakerCounts
    window_days: float
    threshold: float
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "tripped": self.tripped,
            "rate": self.rate if self.counts.merged else None,
            "reverts": self.counts.reverts,
            "incidents": self.counts.incidents,
            "merged": self.counts.merged,
            "window_days": self.window_days,
            "threshold": self.threshold,
            "reason": self.reason,
        }


# (repo, since_epoch_seconds) -> counts in [since, now]
CountsSource = Callable[[str, float], BreakerCounts]


def evaluate(counts: BreakerCounts, cfg: RiskConfig) -> BreakerDecision:
    bad = counts.reverts + counts.incidents
    rate = bad / counts.merged if counts.merged else (float("inf") if bad else 0.0)
    tripped = cfg.breaker_enabled and rate > cfg.breaker_threshold
    shown = "n/a (no merges)" if rate == float("inf") else f"{rate:.1%}"
    reason = (
        f"{counts.reverts} revert(s) + {counts.incidents} incident(s) over {counts.merged} "
        f"merge(s) in {cfg.breaker_window_days:g} days = {shown} "
        f"{'>' if tripped else '<='} {cfg.breaker_threshold:.1%}"
    )
    if not cfg.breaker_enabled:
        reason = "breaker disabled; " + reason
    return BreakerDecision(
        tripped, rate, counts, cfg.breaker_window_days, cfg.breaker_threshold, reason
    )


def check(
    repo: str, source: CountsSource, cfg: RiskConfig, now: float | None = None
) -> BreakerDecision:
    since = (now if now is not None else time.time()) - cfg.breaker_window_days * 86400
    return evaluate(source(repo, since), cfg)


class StoreCounts:
    """Counter table in the shared Store."""

    def __init__(self, store: Store) -> None:
        self.store = store
        store.ensure(DDL)

    def record(self, repo: str, kind: str, ref: str = "", at: float | None = None) -> None:
        if kind not in EVENT_KINDS:
            raise ValueError(f"kind must be one of {EVENT_KINDS}")
        self.store.execute(
            "INSERT INTO risk_events (repo, kind, ref, at) SELECT ?, ?, ?, ? "
            "WHERE ? = '' OR NOT EXISTS (SELECT 1 FROM risk_events WHERE repo=? AND kind=? AND ref=?)",
            (repo, kind, ref, at if at is not None else time.time(), ref, repo, kind, ref),
        )

    def __call__(self, repo: str, since: float) -> BreakerCounts:
        rows = self.store.query(
            "SELECT kind, COUNT(*) AS n FROM risk_events WHERE repo = ? AND at >= ? GROUP BY kind",
            (repo, since),
        )
        n = {r["kind"]: int(r["n"]) for r in rows}
        return BreakerCounts(n.get("revert", 0), n.get("incident", 0), n.get("merge", 0))

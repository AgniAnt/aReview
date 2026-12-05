"""Spec §9 metrics per repo and ISO week.

Reviews are bucketed by `reviews.created`; findings by `findings.posted_at`.
Run-to-run stability needs reruns on unchanged code, which live traffic does
not produce; the eval harness measures it instead, so it is not reported here.

`guardrail_rates` is the revert/incident hook Phase 8's circuit breaker reads:
callers pass counts from whatever source tracks reverts and incidents.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from dataclasses import dataclass, field
from html import escape
from typing import Any

from areview.risk.breaker import DDL as RISK_EVENTS_DDL
from areview.schema.ledger import Outcome
from areview.store import Store


@dataclass
class WeekMetrics:
    repo: str
    week: str  # ISO week, e.g. "2026-W49"
    reviews: int = 0
    incomplete: int = 0
    findings_posted: int = 0
    addressed: int = 0
    outcomes: dict[str, int] = field(default_factory=lambda: {o.value: 0 for o in Outcome})
    usd_total: float = 0.0
    usd_reviews: int = 0  # reviews that reported a dollar cost
    tokens_total: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    merged_prs: int = 0
    reverts: int = 0
    incidents: int = 0

    @property
    def labelled(self) -> int:
        return sum(self.outcomes.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "week": self.week,
            "reviews": self.reviews,
            "findings_posted": self.findings_posted,
            "addressed_rate": _rate(self.addressed, self.findings_posted),
            "outcome_mix": dict(self.outcomes),
            "labelled": self.labelled,
            "false_positive_rate": _rate(self.outcomes[Outcome.WRONG.value], self.labelled),
            "incomplete_rate": _rate(self.incomplete, self.reviews),
            "usd_per_review": round(self.usd_total / self.usd_reviews, 4)
            if self.usd_reviews
            else None,
            "tokens_per_review": round(self.tokens_total / self.reviews) if self.reviews else None,
            "cache_hit_rate": _rate(self.cached_tokens, self.prompt_tokens),
            "merged_prs": self.merged_prs,
            "reverts": self.reverts,
            "incidents": self.incidents,
            "revert_rate": _rate(self.reverts, self.merged_prs),
            "incident_rate": _rate(self.incidents, self.merged_prs),
        }


@dataclass(frozen=True)
class GuardrailRates:
    merged_prs: int
    reverts: int
    incidents: int
    revert_rate: float | None
    incident_rate: float | None


def guardrail_rates(merged_prs: int, reverts: int, incidents: int) -> GuardrailRates:
    """Revert and incident rate per merged PR (§9; input to circuit breakers, §12 Q23)."""
    return GuardrailRates(
        merged_prs,
        reverts,
        incidents,
        _rate(reverts, merged_prs),
        _rate(incidents, merged_prs),
    )


def iso_week(ts: float) -> str:
    y, w, _ = dt.datetime.fromtimestamp(ts, dt.UTC).isocalendar()
    return f"{y}-W{w:02d}"


def compute(
    store: Store, repo: str | None = None, weeks: int = 8, now: float | None = None
) -> list[WeekMetrics]:
    """Metrics for the last `weeks` ISO weeks (including the current one), newest last."""
    now = time.time() if now is None else now
    since = _week_start(now) - (weeks - 1) * 7 * 86400
    where = "created >= ?"
    params: list[float | str] = [since]
    if repo:
        where += " AND repo = ?"
        params.append(repo)
    out: dict[tuple[str, str], WeekMetrics] = {}

    def bucket(r: str, ts: float) -> WeekMetrics:
        key = (r, iso_week(ts))
        if key not in out:
            out[key] = WeekMetrics(r, key[1])
        return out[key]

    for row in store.query(
        f"SELECT repo, status, usage, created FROM reviews WHERE {where}", tuple(params)
    ):
        m = bucket(row["repo"], row["created"])
        m.reviews += 1
        if row["status"] == "incomplete":
            m.incomplete += 1
        usage = json.loads(row["usage"] or "{}")
        if isinstance(usage.get("usd"), int | float):
            m.usd_total += float(usage["usd"])
            m.usd_reviews += 1
        prompt = int(usage.get("prompt_tokens") or 0)
        m.prompt_tokens += prompt
        m.tokens_total += prompt + int(usage.get("completion_tokens") or 0)
        m.cached_tokens += int(usage.get("cached_tokens") or 0)

    fwhere = where.replace("created", "posted_at")
    for row in store.query(
        f"SELECT repo, posted_at, addressed_at, outcome FROM findings "
        f"WHERE comment_id IS NOT NULL AND posted_at IS NOT NULL AND {fwhere}",
        tuple(params),
    ):
        m = bucket(row["repo"], row["posted_at"])
        m.findings_posted += 1
        if row["addressed_at"] is not None:
            m.addressed += 1
        if row["outcome"] in m.outcomes:
            m.outcomes[row["outcome"]] += 1

    store.ensure(RISK_EVENTS_DDL)
    event_where = where.replace("created", "at")
    for row in store.query(
        f"SELECT repo, kind, at FROM risk_events WHERE {event_where}", tuple(params)
    ):
        m = bucket(row["repo"], row["at"])
        if row["kind"] == "merge":
            m.merged_prs += 1
        elif row["kind"] == "revert":
            m.reverts += 1
        elif row["kind"] == "incident":
            m.incidents += 1
    return [out[k] for k in sorted(out)]


def to_json(metrics: list[WeekMetrics]) -> str:
    return json.dumps([m.to_dict() for m in metrics], indent=2)


def _cells(metrics: list[WeekMetrics]) -> tuple[list[str], list[list[str]]]:
    cols = [
        ("repo", "repo"),
        ("week", "week"),
        ("reviews", "reviews"),
        ("posted", "findings_posted"),
        ("addressed", "addressed_rate"),
        ("fixed/wrong/int/dm", "outcome_mix"),
        ("FP", "false_positive_rate"),
        ("incomplete", "incomplete_rate"),
        ("$/review", "usd_per_review"),
        ("tokens/review", "tokens_per_review"),
        ("cache", "cache_hit_rate"),
        ("merged", "merged_prs"),
        ("reverts", "revert_rate"),
        ("incidents", "incident_rate"),
    ]
    rows = []
    for m in metrics:
        d = m.to_dict()
        mix = d["outcome_mix"]
        cells = []
        for _, key in cols:
            v = d[key]
            if key == "outcome_mix":
                v = "/".join(str(mix[o.value]) for o in Outcome)
            elif key.endswith("_rate"):
                v = "-" if v is None else f"{v:.0%}"
            elif v is None:
                v = "-"
            cells.append(str(v))
        rows.append(cells)
    return [c for c, _ in cols], rows


def to_table(metrics: list[WeekMetrics]) -> str:
    header, rows = _cells(metrics)
    widths = [max([len(col), *(len(row[i]) for row in rows)]) for i, col in enumerate(header)]
    lines = ["  ".join(h.ljust(w) for h, w in zip(header, widths, strict=True))]
    lines += ["  ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)) for r in rows]
    return "\n".join(lines)


def to_html(metrics: list[WeekMetrics]) -> str:
    header, rows = _cells(metrics)
    headings = "".join(f'<th scope="col">{escape(cell)}</th>' for cell in header)
    body = "\n".join(
        "<tr>" + "".join(f"<td>{escape(cell)}</td>" for cell in row) + "</tr>" for row in rows
    )
    if not rows:
        body = f'<tr><td colspan="{len(header)}">No reviews or events in this period.</td></tr>'
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>Review metrics</title><style>"
        "body{font:15px system-ui,sans-serif;margin:2rem;color:#17232e;background:#f6f8fa}"
        "main{overflow:auto}table{border-collapse:collapse;background:white}"
        "th,td{padding:.65rem .8rem;text-align:left;border-bottom:1px solid #dce3e8}"
        "th{background:#e5eef5}</style><main><h1>Weekly review metrics</h1>"
        f"<table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></main></html>"
    )


def _week_start(ts: float) -> float:
    d = dt.datetime.fromtimestamp(ts, dt.UTC).date()
    monday = d - dt.timedelta(days=d.weekday())
    return dt.datetime.combine(monday, dt.time(), dt.UTC).timestamp()


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None

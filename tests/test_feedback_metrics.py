from __future__ import annotations

import datetime as dt
import json

from areview.feedback.metrics import compute, guardrail_rates, iso_week, to_html, to_json, to_table
from areview.risk.breaker import StoreCounts
from areview.store import Store
from tests.test_feedback_support import REPO, bug, post

# Wednesday 2026-12-02 (ISO 2026-W49) and the Wednesday before (W48).
NOW = dt.datetime(2026, 12, 2, 12, tzinfo=dt.UTC).timestamp()
LAST_WEEK = NOW - 7 * 86400


def _review(store: Store, ts: float, status: str, usage: dict[str, object]) -> None:
    rid = store.record_review(REPO, 9, 1, "b", "h", status, "{}", usage=usage)
    store.execute("UPDATE reviews SET created=? WHERE id=?", (ts, rid))


def _finding(store: Store, ts: float, outcome: str | None, addressed: bool) -> None:
    row = post(store, bug(), outcome=outcome)
    store.update_finding(row, posted_at=ts, addressed_at=ts + 1 if addressed else None)


def seeded() -> Store:
    store = Store(":memory:")
    store.execute("DELETE FROM reviews")
    usage = {"prompt_tokens": 1000, "completion_tokens": 200, "cached_tokens": 600, "usd": 0.5}
    _review(store, NOW, "complete", usage)
    _review(store, NOW, "complete", {**usage, "usd": 1.5, "cached_tokens": 200})
    _review(store, NOW, "incomplete", {"prompt_tokens": 0, "usd": None})
    _review(store, LAST_WEEK, "complete", usage)
    _review(store, NOW - 60 * 86400, "complete", usage)  # outside an 8-week window
    _finding(store, NOW, "fixed", True)
    _finding(store, NOW, "wrong", False)
    _finding(store, NOW, "wrong", False)
    _finding(store, NOW, None, False)
    _finding(store, LAST_WEEK, "doesnt_matter", True)
    return store


def test_metrics_per_week() -> None:
    store = seeded()
    # `post` also records one review per finding at the real current time; drop those.
    store.execute("DELETE FROM reviews WHERE created > ?", (NOW + 1,))
    rows = compute(store, REPO, weeks=8, now=NOW)
    assert [m.week for m in rows] == ["2026-W48", "2026-W49"]
    w49 = rows[1].to_dict()
    assert w49["reviews"] == 3
    assert w49["findings_posted"] == 4
    assert w49["addressed_rate"] == 0.25
    assert w49["outcome_mix"] == {"fixed": 1, "wrong": 2, "intentional": 0, "doesnt_matter": 0}
    assert w49["labelled"] == 3
    assert w49["false_positive_rate"] == round(2 / 3, 4)
    assert w49["incomplete_rate"] == round(1 / 3, 4)
    assert w49["usd_per_review"] == 1.0  # only reviews that reported a cost
    assert w49["tokens_per_review"] == round(2400 / 3)
    assert w49["cache_hit_rate"] == 0.4  # 800 cached of 2000 prompt tokens
    w48 = rows[0].to_dict()
    assert w48["reviews"] == 1 and w48["addressed_rate"] == 1.0
    assert w48["false_positive_rate"] == 0.0
    assert len(compute(store, REPO, weeks=1, now=NOW)) == 1
    assert json.loads(to_json(rows))[1]["week"] == "2026-W49"
    table = to_table(rows)
    assert "2026-W49" in table and "1/2/0/0" in table and "67%" in table


def test_empty_week_rates_are_none() -> None:
    store = Store(":memory:")
    assert compute(store, REPO, now=NOW) == []
    assert to_table([]).startswith("repo")


def test_iso_week_and_guardrails() -> None:
    assert iso_week(NOW) == "2026-W49"
    g = guardrail_rates(merged_prs=50, reverts=2, incidents=1)
    assert (g.revert_rate, g.incident_rate) == (0.04, 0.02)
    assert guardrail_rates(0, 0, 0).revert_rate is None


def test_guardrail_events_in_weekly_dashboard() -> None:
    store = Store(":memory:")
    events = StoreCounts(store)
    events.record(REPO, "merge", "1", LAST_WEEK)
    events.record(REPO, "merge", "2", LAST_WEEK)
    events.record(REPO, "merge", "2", LAST_WEEK)
    events.record(REPO, "revert", "revert-sha", LAST_WEEK)
    events.record(REPO, "incident", "incident-1", LAST_WEEK)
    rows = compute(store, REPO, now=NOW)
    [week] = rows
    assert (week.merged_prs, week.reverts, week.incidents) == (2, 1, 1)
    assert week.to_dict()["incident_rate"] == 0.5
    page = to_html(rows)
    assert f"<td>{REPO}</td>" in page and "<td>50%</td>" in page

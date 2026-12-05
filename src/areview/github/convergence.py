"""Convergence controls (spec D11; plan §6.1; Q18 default).

A round is a review run on a new head SHA. Rounds 1-2 review the full PR diff.
Round 3 reviews only the commits since the last reviewed head, when that head
is an ancestor of the new one (no force-push); otherwise the full diff. After
round 3 the bot posts no new findings, only one "reconsider the approach"
note. Findings already posted on the PR are passed to the runner as
`prior_posted` so they are not posted again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

from areview.store import Store

MAX_FINDING_ROUNDS = 3
INCREMENTAL_FROM_ROUND = 3

# Review rows that count as "this head was reviewed": a complete review, or a
# round past the cap that only (maybe) posted the rethink note.
REVIEWED = ("complete", "converged")

NOTES_DDL = [
    """
    CREATE TABLE IF NOT EXISTS github_notes (
        repo TEXT NOT NULL,
        pr INTEGER NOT NULL,
        kind TEXT NOT NULL,            -- "rethink"
        head_sha TEXT NOT NULL,
        comment_id INTEGER,
        node_id TEXT,
        created REAL NOT NULL,
        PRIMARY KEY (repo, pr, kind)
    )"""
]


@dataclass(frozen=True)
class RoundPlan:
    round: int
    diff_base: str  # what the runner diffs against: PR base, or the previous head (incremental)
    incremental: bool
    post_findings: bool  # False after round 3
    prior_posted: frozenset[str]


def reviewed_heads(store: Store, repo: str, pr: int) -> list[str]:
    """Distinct reviewed head SHAs, oldest first."""
    heads: list[str] = []
    for row in store.reviews_for(repo, pr):
        if row["status"] in REVIEWED and row["head_sha"] not in heads:
            heads.append(row["head_sha"])
    return heads


def already_reviewed(store: Store, repo: str, pr: int, head_sha: str) -> bool:
    return head_sha in reviewed_heads(store, repo, pr)


def prior_posted(store: Store, repo: str, pr: int) -> frozenset[str]:
    """Finding IDs already shown to the author: inline comments plus findings listed
    in the body of a live review (those have no comment ID of their own)."""
    live = {row["id"] for row in store.reviews_for(repo, pr) if row["posted"]}
    in_body = {
        f.finding_id
        for f in store.findings_for(repo, pr)
        if f.review_id in live and f.disposition == "posted"
    }
    return store.posted_finding_ids(repo, pr) | in_body


def plan_round(
    store: Store,
    repo: str,
    pr: int,
    pr_base: str,
    head_sha: str,
    is_ancestor: Callable[[str, str], bool],
) -> RoundPlan:
    heads = reviewed_heads(store, repo, pr)
    if head_sha in heads:
        raise ValueError(f"{repo}#{pr} head {head_sha} already reviewed")
    rnd = len(heads) + 1
    diff_base, incremental = pr_base, False
    if rnd == INCREMENTAL_FROM_ROUND and heads:
        prev = heads[-1]
        if is_ancestor(prev, head_sha):
            diff_base, incremental = prev, True
    return RoundPlan(
        round=rnd,
        diff_base=diff_base,
        incremental=incremental,
        post_findings=rnd <= MAX_FINDING_ROUNDS,
        prior_posted=prior_posted(store, repo, pr),
    )


def rethink_posted(store: Store, repo: str, pr: int) -> bool:
    store.ensure(NOTES_DDL)
    rows = store.query(
        "SELECT 1 FROM github_notes WHERE repo=? AND pr=? AND kind='rethink'", (repo, pr)
    )
    return bool(rows)


def record_note(
    store: Store,
    repo: str,
    pr: int,
    head_sha: str,
    comment_id: int | None,
    node_id: str | None,
    created: float,
) -> None:
    store.ensure(NOTES_DDL)
    store.execute(
        "INSERT OR IGNORE INTO github_notes VALUES (?,?,?,?,?,?,?)",
        (repo, pr, "rethink", head_sha, comment_id, node_id, created),
    )


def converged_result(round_: int) -> str:
    return json.dumps({"status": "converged", "round": round_})

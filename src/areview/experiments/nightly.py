"""Nightly sweep of pre-existing bugs (D11, Q22).

During PR review, a candidate on lines older than `base_ref` is about code the
PR did not write. D11 diverts it from PR comments to this sweep, which files at
most K issues per night, each with evidence, labelled `areview-preexisting`.

Flow:
1. `ledger_candidates` reads findings explicitly diverted from the PR diff.
   It keeps confirmed findings with evidence whose lines predate the review's
   base (`predates_base`, a `git blame` check).
2. `run_nightly` dedupes them by finding ID against earlier sweeps (table
   `experiments_nightly`) and files issues, recording each one only after the
   GitHub API returns its number (D13). Dry-run prints instead of filing.

Use the optional `nightly_batch` step to verify candidates again in the current
checkout before filing. Direct runs use the original review findings.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from areview.github.client import GitHub
from areview.impact.git import GitError, Repo
from areview.schema.ledger import Disposition, LedgerEntry, Verdict
from areview.store import Store

LABEL = "areview-preexisting"

DDL = [
    """
    CREATE TABLE IF NOT EXISTS experiments_nightly (
        repo TEXT NOT NULL,
        finding_id TEXT NOT NULL,
        issue_number INTEGER NOT NULL,
        title TEXT NOT NULL,
        filed REAL NOT NULL,
        PRIMARY KEY (repo, finding_id)
    )"""
]

_BLAME_HEADER = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64}) \d+ (\d+)\b")


def predates_base(
    repo: Repo, path: str, lines: tuple[int, int], base_ref: str, head_ref: str = "HEAD"
) -> bool:
    """True when every line in `lines` of `path` at `head_ref` was last changed by a
    commit reachable from `base_ref`, i.e. the PR did not touch it. Any lookup
    failure (missing file, range past the end) returns False: not proven old."""
    start, end = lines
    if start < 1 or end < start:
        return False
    try:
        head = repo.resolve(head_ref)
        base = repo.resolve(base_ref)
        out = repo.git("blame", "--line-porcelain", "-L", f"{start},{end}", head, "--", path)
    except GitError:
        return False
    matches = [m for line in out.splitlines() if (m := _BLAME_HEADER.match(line))]
    if len(matches) != end - start + 1 or any(
        int(m.group(2)) != line for line, m in enumerate(matches, start)
    ):
        return False
    for c in {m.group(1) for m in matches}:
        merge_base = repo.git("merge-base", c, base, check=False).strip()
        if merge_base != c:  # c is not an ancestor of base: the line changed in the PR
            return False
    return True


@dataclass(frozen=True)
class Candidate:
    repo: str  # owner/name
    pr: int
    base_sha: str
    entry: LedgerEntry


def ledger_candidates(
    store: Store, repo_slug: str, checkout: Repo, blame: Callable[..., bool] = predates_base
) -> list[Candidate]:
    """Confirmed, evidenced, unposted ledger findings on lines older than the base."""
    base_by_review = {
        int(r["id"]): str(r["base_sha"])
        for r in store.query(
            "SELECT id, base_sha FROM reviews WHERE repo=? AND status='complete'", (repo_slug,)
        )
    }
    rows = store.findings_for(repo_slug)
    resolved = {r.finding_id for r in rows if r.addressed_at is not None or r.outcome is not None}
    out: list[Candidate] = []
    seen: set[str] = set()
    for row in reversed(rows):
        e = row.entry
        if (
            row.comment_id is not None
            or row.disposition != Disposition.DROPPED_OUTSIDE_DIFF
            or e.finding_id in seen
            or e.finding_id in resolved
        ):
            continue
        if e.verdict not in (Verdict.CONFIRMED, Verdict.DETERMINISTIC) or not e.evidence.strip():
            continue  # D3: no evidence, no issue
        base = base_by_review.get(row.review_id)
        if base is None or not blame(
            checkout, e.bug.changed_file, e.bug.line_range, base, e.head_sha
        ):
            continue
        seen.add(e.finding_id)
        out.append(Candidate(repo_slug, row.pr, base, e))
    return out


def issue_title(c: Candidate) -> str:
    b = c.entry.bug
    return f"[areview] Pre-existing {b.bug_category.value} in {b.changed_file}:{b.changed_lines}: {b.summary}"[
        :240
    ]


def issue_body(c: Candidate) -> str:
    e = c.entry
    b = e.bug
    return "\n".join(
        [
            f"While reviewing #{c.pr}, aReview found a bug on lines that predate the PR's base "
            f"(`{c.base_sha[:12]}`), so it was not posted on the PR (D11).",
            "",
            f"**Where:** `{b.changed_file}` lines {b.changed_lines} (at `{e.head_sha[:12]}`)",
            f"**Category:** `{b.bug_category.value}`",
            f"**Verifier:** {e.verdict.value}"
            + (f" ({e.verdict_reason})" if e.verdict_reason else ""),
            "",
            "### What goes wrong",
            b.comment,
            "",
            "### Evidence",
            e.evidence,
            "",
            "No fix has been applied. Please confirm and fix by hand.",
            "",
            f"<!-- areview-finding:{e.finding_id} -->",
        ]
    )


@dataclass
class NightlyResult:
    filed: list[tuple[str, str, int]] = field(default_factory=list)  # (repo, finding_id, issue)
    would_file: list[tuple[str, str, str]] = field(
        default_factory=list
    )  # dry run: (repo, fid, title)
    already_filed: list[tuple[str, str]] = field(default_factory=list)
    deferred: list[tuple[str, str]] = field(default_factory=list)  # over the K cap; next night


def filed_ids(store: Store, repo: str) -> set[str]:
    store.ensure(DDL)
    rows = store.query("SELECT finding_id FROM experiments_nightly WHERE repo=?", (repo,))
    return {str(r["finding_id"]) for r in rows}


def run_nightly(
    store: Store,
    gh: GitHub,
    candidates: list[Candidate],
    max_issues: int,
    dry_run: bool = False,
    out: Callable[[str], None] = print,
) -> NightlyResult:
    if max_issues < 0:
        raise ValueError("max_issues must be nonnegative")
    store.ensure(DDL)
    result = NightlyResult()
    budget = max_issues
    by_repo: dict[str, list[Candidate]] = {}
    for c in candidates:
        by_repo.setdefault(c.repo, []).append(c)
    for repo in sorted(by_repo):
        done = filed_ids(store, repo)
        group = sorted(
            by_repo[repo],
            # deterministic (proven) findings first, then by location for a stable order
            key=lambda c: (
                c.entry.verdict is not Verdict.DETERMINISTIC,
                c.entry.bug.changed_file,
                c.entry.bug.line_range,
            ),
        )
        seen: set[str] = set()
        for c in group:
            fid = c.entry.finding_id
            if fid in seen:
                continue
            seen.add(fid)
            if fid in done:
                result.already_filed.append((repo, fid))
                continue
            if budget <= 0:
                result.deferred.append((repo, fid))
                continue
            title = issue_title(c)
            if dry_run:
                budget -= 1
                out(f"[dry-run] {repo}: would file '{title}' (label {LABEL})")
                result.would_file.append((repo, fid, title))
                continue
            # Serialize the duplicate check and filing across sweep processes.
            with store.tx() as conn:
                if conn.execute(
                    "SELECT 1 FROM experiments_nightly WHERE repo=? AND finding_id=?", (repo, fid)
                ).fetchone():
                    result.already_filed.append((repo, fid))
                    continue
                number = gh.create_issue(repo, title, issue_body(c), labels=[LABEL])
                conn.execute(
                    "INSERT INTO experiments_nightly (repo, finding_id, issue_number, title, filed) "
                    "VALUES (?,?,?,?,?)",
                    (repo, fid, number, title, time.time()),
                )
            budget -= 1
            out(f"{repo}: filed #{number} {title}")
            result.filed.append((repo, fid, number))
    return result

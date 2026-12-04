"""Diff-based "addressed" detection (spec §9, D9).

A posted finding is addressed when a later commit on the PR modifies or
deletes lines that overlap its `changed_lines` in `changed_file`, both read at
the finding's head SHA. We diff finding-head..new-head with rename detection,
so a finding on a file that was later renamed is still followed.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from areview.impact.diff import FileChange, parse_diff
from areview.impact.git import GitError, Repo
from areview.store import FindingRow, Store

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class AddressedResult:
    row_id: int
    addressed: bool
    reason: str


def touches(change: FileChange, start: int, end: int) -> bool:
    """True when `change` modifies, deletes, or inserts inside lines start..end (base side)."""
    if any(start <= n <= end for n in change.removed_lines):
        return True
    # Pure-insertion hunks mark the base line they follow; an insertion after
    # line n in [start, end) lands between flagged lines.
    anchors = change.base_lines - change.removed_lines
    return any(start <= n < end for n in anchors)


def is_addressed(repo: Repo, finding: FindingRow, new_head: str) -> AddressedResult:
    bug = finding.entry.bug
    old_head = finding.head_sha
    if _same_commit(repo, old_head, new_head):
        return AddressedResult(finding.id, False, "new head is the finding's own head")
    if _is_ancestor(repo, new_head, old_head):
        return AddressedResult(finding.id, False, "new head is not later than the finding's head")
    start, end = bug.line_range
    for change in parse_diff(repo.diff(old_head, new_head)):
        if change.old_path != bug.changed_file:
            continue
        if change.is_removed:
            return AddressedResult(finding.id, True, "file deleted")
        if touches(change, start, end):
            where = f" (now {change.path})" if change.path != change.old_path else ""
            return AddressedResult(finding.id, True, f"lines {bug.changed_lines} changed{where}")
        return AddressedResult(finding.id, False, "file changed elsewhere")
    return AddressedResult(finding.id, False, "file unchanged")


def detect_addressed(
    store: Store, repo: Repo, repo_name: str, pr: int, new_head: str, *, now: float | None = None
) -> list[AddressedResult]:
    """Check every posted, not-yet-addressed finding of the PR against `new_head`."""
    results: list[AddressedResult] = []
    for row in store.findings_for(repo_name, pr):
        if row.comment_id is None or row.addressed_at is not None:
            continue
        try:
            res = is_addressed(repo, row, new_head)
        except GitError as e:  # e.g. a force-push dropped the finding's head commit
            log.warning("addressed check failed for finding %s: %s", row.id, e)
            res = AddressedResult(row.id, False, f"git error: {e}")
        if res.addressed:
            store.update_finding(row.id, addressed_at=now if now is not None else time.time())
        results.append(res)
    return results


def _same_commit(repo: Repo, a: str, b: str) -> bool:
    return a == b or repo.resolve(a) == repo.resolve(b)


def _is_ancestor(repo: Repo, a: str, b: str) -> bool:
    try:
        repo.git("merge-base", "--is-ancestor", a, b)
    except GitError:
        return False
    return True

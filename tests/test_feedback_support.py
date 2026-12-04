"""Shared helpers for the feedback tests (no tests here)."""

from __future__ import annotations

import itertools
import subprocess
from pathlib import Path

from areview.impact.git import Repo
from areview.schema.bugs import Bug, BugCategory
from areview.schema.ledger import Disposition, LedgerEntry, Verdict, finding_id
from areview.store import Store

REPO = "o/r"
_IDS = itertools.count(5000)


class GitRepo:
    """Throwaway git repo isolated from the developer's global git config."""

    def __init__(self, root: Path) -> None:
        self.root = root / "proj"
        self.root.mkdir(parents=True)
        self.env = {
            "HOME": str(root),
            "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        self.git("init", "-q", "-b", "main")
        self.repo = Repo(self.root)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(
        self,
        files: dict[str, str | None] | None = None,
        renames: dict[str, str] | None = None,
    ) -> str:
        for old, new in (renames or {}).items():
            self.git("mv", old, new)
        for rel, content in (files or {}).items():
            p = self.root / rel
            if content is None:
                p.unlink()
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")


def bug(
    file: str = "a.py",
    lines: str = "3",
    summary: str = "Null check missing before dereference",
    comment: str = "a.py:3 crashes when x is None; see test_x.",
    category: BugCategory = BugCategory.LOGIC_ERROR,
) -> Bug:
    return Bug(
        changed_file=file,
        changed_lines=lines,
        bug_category=category,
        summary=summary,
        comment=comment,
        diff_fix_suggestion="```diff\n-a\n+b\n```",
    )


def entry(b: Bug, head: str = "h1", symbol: str = "m.f") -> LedgerEntry:
    return LedgerEntry(
        finding_id=finding_id(b.changed_file, symbol, b.bug_category.value),
        head_sha=head,
        source="analyze",
        bug=b,
        verdict=Verdict.CONFIRMED,
        disposition=Disposition.POSTED,
        symbol=symbol,
    )


def post(
    store: Store,
    b: Bug,
    *,
    pr: int = 1,
    head: str = "h1",
    comment_id: int | None = None,
    posted: bool = True,
    repo: str = REPO,
    outcome: str | None = None,
    source: str = "rule",
) -> int:
    if posted and comment_id is None:
        comment_id = next(_IDS)
    rid = store.record_review(repo, pr, 1, "base", head, "complete", "{}", posted=True)
    row = store.record_finding(repo, pr, rid, entry(b, head), comment_id=comment_id, node_id="N")
    if outcome is not None:
        store.update_finding(row, outcome=outcome, outcome_source=source)
    return row

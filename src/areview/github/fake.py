"""In-memory GitHub double for tests. Records every write."""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any

from areview.github.client import PostedComment, ReviewComment


@dataclass
class FakeGitHub:
    pulls: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    reviews: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    review_comments: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)
    reactions: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    check_runs: list[dict[str, Any]] = field(default_factory=list)
    issue_comments: list[dict[str, Any]] = field(default_factory=list)
    issues: list[dict[str, Any]] = field(default_factory=list)
    posted_reviews: list[dict[str, Any]] = field(default_factory=list)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1000))

    def add_pull(self, repo: str, pr: int, head_sha: str, base_sha: str, **extra: Any) -> None:
        self.pulls[(repo, pr)] = {
            "number": pr,
            "head": {"sha": head_sha, "ref": extra.pop("head_ref", "feature")},
            "base": {"sha": base_sha, "ref": extra.pop("base_ref", "main")},
            "user": {"login": extra.pop("author", "dev"), "type": "User"},
            "body": extra.pop("body", ""),
            "draft": False,
            **extra,
        }

    def get_pull(self, repo: str, pr: int) -> dict[str, Any]:
        return self.pulls[(repo, pr)]

    def create_review(
        self, repo: str, pr: int, commit_sha: str, body: str, comments: list[ReviewComment]
    ) -> list[PostedComment]:
        posted = []
        for c in comments:
            cid = next(self._ids)
            posted.append(PostedComment(cid, f"PRRC_{cid}", c.path, c.line, c.body))
            self.review_comments.setdefault((repo, pr), []).append(
                {
                    "id": cid,
                    "node_id": f"PRRC_{cid}",
                    "path": c.path,
                    "line": c.line,
                    "body": c.body,
                    "user": {"login": "areview[bot]", "type": "Bot"},
                    "in_reply_to_id": None,
                }
            )
        self.posted_reviews.append(
            {"repo": repo, "pr": pr, "commit_sha": commit_sha, "body": body, "comments": comments}
        )
        return posted

    def create_issue_comment(self, repo: str, pr: int, body: str) -> PostedComment:
        cid = next(self._ids)
        self.issue_comments.append({"repo": repo, "pr": pr, "id": cid, "body": body})
        return PostedComment(cid, f"IC_{cid}", "", None, body)

    def create_check_run(
        self,
        repo: str,
        head_sha: str,
        name: str,
        conclusion: str | None,
        title: str,
        summary: str,
        status: str = "completed",
        text: str = "",
    ) -> int:
        cid = next(self._ids)
        self.check_runs.append(
            {
                "id": cid,
                "repo": repo,
                "head_sha": head_sha,
                "name": name,
                "conclusion": conclusion,
                "title": title,
                "summary": summary,
                "status": status,
                "text": text,
            }
        )
        return cid

    def update_check_run(
        self, repo: str, check_id: int, conclusion: str, title: str, summary: str
    ) -> None:
        check = next(c for c in self.check_runs if c["repo"] == repo and c["id"] == check_id)
        check.update(conclusion=conclusion, title=title, summary=summary)

    def list_reviews(self, repo: str, pr: int) -> list[dict[str, Any]]:
        return list(self.reviews.get((repo, pr), []))

    def list_review_comments(self, repo: str, pr: int) -> list[dict[str, Any]]:
        return list(self.review_comments.get((repo, pr), []))

    def comment_reactions(self, repo: str, comment_id: int) -> list[dict[str, Any]]:
        return list(self.reactions.get(comment_id, []))

    def create_issue(
        self, repo: str, title: str, body: str, labels: list[str] | None = None
    ) -> int:
        n = len(self.issues) + 1
        self.issues.append(
            {"repo": repo, "number": n, "title": title, "body": body, "labels": labels or []}
        )
        return n

    def compare(self, repo: str, base: str, head: str) -> dict[str, Any]:
        return {"status": "ahead", "base": base, "head": head}

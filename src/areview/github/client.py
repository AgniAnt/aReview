"""GitHub access (plan §6.1).

`GitHub` is the interface every phase uses; `HttpGitHub` talks to the REST
API with a GitHub App installation token; `FakeGitHub` (in
`areview.github.fake`) records calls for tests.

Credential split (D5): only the poster/worker process holds a token. The
review pipeline that reads untrusted PR content never sees it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

import httpx
import jwt

API = "https://api.github.com"
LOOPBACK: Final = frozenset({"localhost", "127.0.0.1", "::1"})

# Installation tokens are always requested down-scoped. Nothing here can write
# repository contents, so no code path can commit, push, or merge (D14).
POSTER_PERMISSIONS: Final = {"contents": "read", "pull_requests": "write", "checks": "write"}
CHECKOUT_PERMISSIONS: Final = {"contents": "read"}


def require_secure_url(url: str, what: str) -> str:
    """Credentials travel only over HTTPS; plain HTTP is allowed for loopback test doubles."""
    parts = urlsplit(url)
    if parts.username or parts.password or not parts.hostname:
        raise ValueError(f"{what} must be a URL with a host and no embedded credentials")
    if parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK):
        return url.rstrip("/")
    raise ValueError(f"{what} must use https (http is allowed only for loopback)")


@dataclass(frozen=True)
class ReviewComment:
    path: str
    line: int  # head line (RIGHT side)
    body: str
    start_line: int | None = None  # for multi-line comments

    def to_api(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "path": self.path,
            "line": self.line,
            "side": "RIGHT",
            "body": self.body,
        }
        if self.start_line is not None and self.start_line < self.line:
            d["start_line"] = self.start_line
            d["start_side"] = "RIGHT"
        return d


@dataclass(frozen=True)
class PostedComment:
    id: int  # integer database ID
    node_id: str  # GraphQL node ID
    path: str
    line: int | None
    body: str


class GitHub(Protocol):
    def get_pull(self, repo: str, pr: int) -> dict[str, Any]: ...

    def create_review(
        self, repo: str, pr: int, commit_sha: str, body: str, comments: list[ReviewComment]
    ) -> list[PostedComment]:
        """Create a COMMENT review (never APPROVE; D2) and return the posted inline comments."""
        ...

    def create_issue_comment(self, repo: str, pr: int, body: str) -> PostedComment: ...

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
    ) -> int: ...

    def update_check_run(
        self, repo: str, check_id: int, conclusion: str, title: str, summary: str
    ) -> None: ...

    def list_reviews(self, repo: str, pr: int) -> list[dict[str, Any]]: ...

    def list_review_comments(self, repo: str, pr: int) -> list[dict[str, Any]]: ...

    def comment_reactions(self, repo: str, comment_id: int) -> list[dict[str, Any]]: ...

    def create_issue(
        self, repo: str, title: str, body: str, labels: list[str] | None = None
    ) -> int: ...

    def compare(self, repo: str, base: str, head: str) -> dict[str, Any]: ...


class AppAuth:
    """GitHub App authentication: app JWT -> per-installation access token (cached)."""

    def __init__(
        self,
        app_id: str,
        private_key_pem: str,
        http: httpx.Client | None = None,
        *,
        read_issues: bool = False,
    ) -> None:
        self.app_id = app_id
        self.private_key = private_key_pem
        self.http = http or httpx.Client(base_url=API, timeout=30)
        self.read_issues = read_issues  # linked tickets (Phase 7) need Issues: read
        self._tokens: dict[tuple[int, bool], tuple[str, float]] = {}

    def app_jwt(self) -> str:
        now = int(time.time())
        payload = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(payload, self.private_key, algorithm="RS256")

    def installation_token(self, installation_id: int, *, contents_only: bool = False) -> str:
        key = (installation_id, contents_only)
        cached = self._tokens.get(key)
        if cached and cached[1] - time.time() > 120:
            return cached[0]
        permissions = dict(CHECKOUT_PERMISSIONS if contents_only else POSTER_PERMISSIONS)
        if self.read_issues and not contents_only:
            permissions["issues"] = "read"
        r = self.http.post(
            f"/app/installations/{installation_id}/access_tokens",
            headers={
                "Authorization": f"Bearer {self.app_jwt()}",
                "Accept": "application/vnd.github+json",
            },
            json={"permissions": permissions},
        )
        r.raise_for_status()
        data = r.json()
        # Tokens last an hour; refresh with margin rather than parsing expires_at.
        self._tokens[key] = (data["token"], time.time() + 3300)
        return str(data["token"])


class HttpGitHub:
    def __init__(self, token: str, http: httpx.Client | None = None) -> None:
        self.http = http or httpx.Client(base_url=API, timeout=30)
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _req(self, method: str, url: str, **kw: Any) -> Any:
        r = self.http.request(method, url, headers=self.headers, **kw)
        r.raise_for_status()
        return r.json() if r.content else None

    def _paged(self, url: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self._req("GET", url, params={"per_page": 100, "page": page})
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def get_pull(self, repo: str, pr: int) -> dict[str, Any]:
        return dict(self._req("GET", f"/repos/{repo}/pulls/{pr}"))

    def create_review(
        self, repo: str, pr: int, commit_sha: str, body: str, comments: list[ReviewComment]
    ) -> list[PostedComment]:
        review = self._req(
            "POST",
            f"/repos/{repo}/pulls/{pr}/reviews",
            json={
                "commit_id": commit_sha,
                "body": body,
                "event": "COMMENT",
                "comments": [c.to_api() for c in comments],
            },
        )
        posted = self._paged(f"/repos/{repo}/pulls/{pr}/reviews/{review['id']}/comments")
        return [
            PostedComment(int(c["id"]), str(c["node_id"]), c["path"], c.get("line"), c["body"])
            for c in posted
        ]

    def create_issue_comment(self, repo: str, pr: int, body: str) -> PostedComment:
        c = self._req("POST", f"/repos/{repo}/issues/{pr}/comments", json={"body": body})
        return PostedComment(int(c["id"]), str(c["node_id"]), "", None, c["body"])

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
        body: dict[str, Any] = {
            "name": name,
            "head_sha": head_sha,
            "status": status,
            "output": {"title": title, "summary": summary[:65000], "text": text[:65000]},
        }
        if status == "completed":
            body["conclusion"] = conclusion or "neutral"
        return int(self._req("POST", f"/repos/{repo}/check-runs", json=body)["id"])

    def update_check_run(
        self, repo: str, check_id: int, conclusion: str, title: str, summary: str
    ) -> None:
        self._req(
            "PATCH",
            f"/repos/{repo}/check-runs/{check_id}",
            json={"conclusion": conclusion, "output": {"title": title, "summary": summary[:65000]}},
        )

    def list_reviews(self, repo: str, pr: int) -> list[dict[str, Any]]:
        return self._paged(f"/repos/{repo}/pulls/{pr}/reviews")

    def list_review_comments(self, repo: str, pr: int) -> list[dict[str, Any]]:
        return self._paged(f"/repos/{repo}/pulls/{pr}/comments")

    def comment_reactions(self, repo: str, comment_id: int) -> list[dict[str, Any]]:
        return self._paged(f"/repos/{repo}/pulls/comments/{comment_id}/reactions")

    def create_issue(
        self, repo: str, title: str, body: str, labels: list[str] | None = None
    ) -> int:
        data = self._req(
            "POST",
            f"/repos/{repo}/issues",
            json={"title": title, "body": body, "labels": labels or []},
        )
        return int(data["number"])

    def compare(self, repo: str, base: str, head: str) -> dict[str, Any]:
        return dict(self._req("GET", f"/repos/{repo}/compare/{base}...{head}"))

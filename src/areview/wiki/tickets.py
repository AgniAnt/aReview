"""Linked-ticket context (spec §2.3; plan §9).

The PR's linked issues are found from closing keywords ("Fixes #12",
"closes owner/name#7", "Resolves: #3") in the PR title and body, then fetched
read-only. Ticket text is untrusted (D5) and size-capped.

Ticket-intent checks stay off (Q34): the tool gives background only. Its
description tells the model not to report whether the PR meets the ticket's
acceptance criteria; that stays off until it shows precision on the eval.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from areview.context.untrusted import wrap
from areview.github.client import GitHub, HttpGitHub
from areview.llm.base import ToolSpec, strict_object

MAX_TICKET_CHARS = 4000
MAX_TOTAL_CHARS = 12000
MAX_TICKETS = 5

CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?:\s*:\s*|\s+)"
    r"(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<n>\d+)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Ticket:
    repo: str
    number: int
    title: str
    body: str
    url: str = ""
    state: str = ""

    def render(self, max_chars: int = MAX_TICKET_CHARS) -> str:
        body = self.body or ""
        if len(body) > max_chars:
            body = body[:max_chars] + f"\n... ({len(self.body) - max_chars} more chars)"
        head = f"{self.repo}#{self.number} [{self.state}] {self.title}".strip()
        return f"{head}\n{self.url}\n\n{body}".strip()


def linked_issues(text: str, repo: str) -> list[tuple[str, int]]:
    """(repo, number) pairs named with a closing keyword, in order, deduplicated."""
    out: dict[tuple[str, int], None] = {}
    for m in CLOSING.finditer(text or ""):
        out[(m.group("repo") or repo, int(m.group("n")))] = None
    return list(out)


class TicketSource(Protocol):
    def linked(self, repo: str, pr: int) -> list[Ticket]: ...


IssueFetcher = Callable[[str, int], dict[str, Any]]  # (repo, number) -> GitHub issue JSON


def http_issue_fetcher(gh: HttpGitHub) -> IssueFetcher:
    """Fetch issues with the same read-only HTTP client and token as `HttpGitHub`."""

    def fetch(repo: str, number: int) -> dict[str, Any]:
        r = gh.http.get(f"/repos/{repo}/issues/{number}", headers=gh.headers)
        r.raise_for_status()
        return dict(r.json())

    return fetch


def gh_cli_issue_fetcher(timeout: float = 20) -> IssueFetcher:
    """Fetch issues with the `gh` CLI (local use; needs `gh auth login`)."""

    def fetch(repo: str, number: int) -> dict[str, Any]:
        proc = subprocess.run(
            ["gh", "issue", "view", str(number), "--repo", repo, "--json", "title,body,url,state"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh issue view {repo}#{number}: {proc.stderr.strip()}")
        data: dict[str, Any] = json.loads(proc.stdout)
        data["html_url"] = data.pop("url", "")
        return data

    return fetch


@dataclass
class GitHubIssueSource:
    github: GitHub  # for the PR title and body
    fetch_issue: IssueFetcher
    max_tickets: int = MAX_TICKETS
    allow_cross_repo: bool = True

    def linked(self, repo: str, pr: int) -> list[Ticket]:
        pull = self.github.get_pull(repo, pr)
        text = f"{pull.get('title') or ''}\n{pull.get('body') or ''}"
        refs = [
            (r, n)
            for r, n in linked_issues(text, repo)
            if (self.allow_cross_repo and r.casefold() != repo.casefold())
            or (r.casefold() == repo.casefold() and n != pr)
        ]
        out: list[Ticket] = []
        for r, n in refs[: self.max_tickets]:
            try:
                data = self.fetch_issue(r, n)
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (403, 404):
                    raise
                continue  # linked issue may be private or unavailable
            if data.get("pull_request"):
                continue  # "#N" names a PR, not an issue
            out.append(
                Ticket(
                    repo=r,
                    number=n,
                    title=str(data.get("title") or ""),
                    body=str(data.get("body") or ""),
                    url=str(data.get("html_url") or ""),
                    state=str(data.get("state") or ""),
                )
            )
        return out


@dataclass
class TicketTools:
    source: TicketSource
    repo: str
    pr: int

    def linked_tickets(self, _args: dict[str, Any]) -> str:
        try:
            tickets = self.source.linked(self.repo, self.pr)
        except (httpx.HTTPError, RuntimeError, OSError, subprocess.SubprocessError) as e:
            return f"error: could not fetch linked tickets ({type(e).__name__})"
        if not tickets:
            return "no linked tickets (no 'Fixes #N' / 'Closes #N' in the PR title or body)"
        parts: list[str] = []
        used = 0
        for t in tickets:
            text = wrap(f"ticket:{t.repo}#{t.number}", t.render())
            if used + len(text) > MAX_TOTAL_CHARS:
                parts.append(f"... {len(tickets) - len(parts)} more tickets omitted (size cap)")
                break
            parts.append(text)
            used += len(text) + 2
        return "\n\n".join(parts)

    def specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                "linked_tickets",
                "Issues this PR says it fixes or closes, as background on what the change "
                "is meant to do. Context only: do not report whether the PR meets the "
                "ticket's acceptance criteria; report only bugs shown in the code.",
                strict_object({}),
                self.linked_tickets,
            )
        ]

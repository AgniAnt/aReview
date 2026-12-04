"""Update the wiki from durable default-branch push jobs."""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass

from areview.impact.git import GitError, Repo
from areview.llm.base import LLM
from areview.store import Job, Store
from areview.wiki.crawl import CrawlConfig, Crawler, CrawlStats
from areview.wiki.store import RefreshChanged, RefreshRevision, WikiStore

log = logging.getLogger(__name__)
KIND = "wiki_refresh"


@dataclass(frozen=True)
class RefreshResult:
    job_id: int
    status: str
    stats: CrawlStats | None = None
    error: str | None = None


class WikiRefreshProcessor:
    def __init__(
        self,
        store: Store,
        checkout: Callable[[Job], AbstractContextManager[Repo]],
        *,
        llm: LLM | None = None,
        config: CrawlConfig | None = None,
    ) -> None:
        self.store = store
        self.checkout = checkout
        self.wiki = WikiStore(store)
        self.crawler = Crawler(self.wiki, llm, config)

    def run_once(self) -> RefreshResult | None:
        job = self.store.claim((KIND,))
        if job is None:
            return None
        try:
            with self.checkout(job) as repo:
                result = self._refresh(job, repo)
        except Exception as e:  # noqa: BLE001 - failed jobs must be recorded and the worker kept alive
            log.exception("wiki refresh job %s failed", job.id)
            result = RefreshResult(job.id, "failed", error=f"{type(e).__name__}: {e}")
        self.store.finish(job.id, result.status, result.error)
        return result

    def _refresh(self, job: Job, repo: Repo) -> RefreshResult:
        head = repo.resolve(job.head_sha)
        while True:
            current = self.wiki.refresh_head(job.repo)
            if current is not None and current[1] >= job.id:
                status = "done" if current[1] == job.id else "superseded"
                return RefreshResult(job.id, status)
            revision = RefreshRevision(job.id, current[1] if current else None)
            paths = _changed_paths(repo, current[0], head) if current else None
            try:
                if paths is None or job.payload.get("full"):
                    stats = self.crawler.crawl(repo, job.repo, head, revision=revision)
                else:
                    stats = self.crawler.refresh(repo, job.repo, head, paths, revision=revision)
            except RefreshChanged:
                continue  # rebuild against the last committed revision
            return RefreshResult(job.id, "done", stats)


def _changed_paths(repo: Repo, previous: str, head: str) -> list[str] | None:
    # Diff from the last applied revision to catch paths from superseded push jobs,
    # even when the webhook's commit list is incomplete or was a force push.
    try:
        base = repo.resolve(previous)
        paths = repo.git("diff", "--name-only", "-z", "--no-renames", base, head, "--")
    except GitError:
        return None  # an unavailable previous commit calls for a full rebuild
    return [p for p in paths.split("\0") if p]

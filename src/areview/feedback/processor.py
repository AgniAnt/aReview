"""Worker for `feedback` jobs (plan §7).

Phase 4's webhook service enqueues `kind="feedback"` jobs. The payload is one of:

    {"before": "<sha>", "after": "<sha>", ...}   pull_request synchronize
    anything else (e.g. {"event": "pull_request_review_comment", "comment_id": N})
                                                 a reply or reaction on the PR

Every job runs addressed detection against the PR head (`after`, else the
job's head SHA), then relabels outcomes. Running detection on comment events
too keeps it correct when `Store.enqueue` supersedes a queued synchronize job
with a later comment job for the same PR. Labelled findings are then embedded
for the comment filter when an embedder is configured.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace

from areview.feedback import FeedbackConfig
from areview.feedback.addressed import AddressedResult, detect_addressed
from areview.feedback.embed import Embedder
from areview.feedback.filter import index_repo
from areview.feedback.outcomes import Label, label_pr
from areview.github.client import GitHub
from areview.impact.git import Repo
from areview.llm.base import LLM
from areview.store import Job, Store

log = logging.getLogger(__name__)

KIND = "feedback"


@dataclass
class JobReport:
    job_id: int
    addressed: list[AddressedResult] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)
    indexed: int = 0


class FeedbackProcessor:
    def __init__(
        self,
        store: Store,
        github: Callable[[Job], GitHub],
        repo_for: Callable[[Job], Repo | AbstractContextManager[Repo]],
        *,
        llm: LLM | None = None,
        embedder: Embedder | None = None,
        cfg: FeedbackConfig | None = None,
        refresh_refs: bool = False,
    ) -> None:
        """`github` returns a client for the job's installation; `repo_for` a local
        read-only clone of the job's repo with the PR's commits fetched."""
        self.store = store
        self.github = github
        self.repo_for = repo_for
        self.cfg = cfg or FeedbackConfig()
        self.llm = llm if self.cfg.use_model_labeller else None
        self.embedder = embedder
        self.refresh_refs = refresh_refs

    def run_once(self) -> JobReport | None:
        job = self.store.claim((KIND,))
        if job is None:
            return None
        try:
            report = self.process(job)
        except Exception as e:  # a failed job must be visible, never silently done
            log.exception("feedback job %s failed", job.id)
            self.store.finish(job.id, "failed", f"{type(e).__name__}: {e}")
            return JobReport(job.id)
        self.store.finish(job.id, "done")
        return report

    def process(self, job: Job) -> JobReport:
        report = JobReport(job.id)
        p = job.payload
        gh = self.github(job)
        new_head = str(p.get("after") or job.head_sha)
        if self.refresh_refs:
            if not self.store.posted_finding_ids(job.repo, job.pr):
                return report
            pull = gh.get_pull(job.repo, job.pr)
            new_head = str(pull["head"]["sha"])
            job = replace(job, head_sha=new_head, base_sha=str(pull["base"]["sha"]))
        if new_head:
            checkout = self.repo_for(job)
            with nullcontext(checkout) if isinstance(checkout, Repo) else checkout as repo:
                report.addressed = detect_addressed(self.store, repo, job.repo, job.pr, new_head)
        report.labels = label_pr(self.store, gh, job.repo, job.pr, self.llm)
        if self.embedder is not None:
            report.indexed = index_repo(self.store, self.embedder, job.repo)
        return report

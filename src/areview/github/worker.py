"""Review worker (plan §6.1): claim a "review" job, check out, run, post.

The worker holds the GitHub credential and hands the runner only a read-only
checkout, two SHAs, and options (D5, D6). It claims only "review" jobs;
"feedback" and "wiki_refresh" jobs belong to Phases 5 and 7.
"""

from __future__ import annotations

import logging
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from areview.agent.review import ReviewRun
from areview.github import convergence
from areview.github.checkout import CheckoutProvider
from areview.github.client import GitHub, HttpGitHub
from areview.github.poster import Poster
from areview.impact.git import Repo
from areview.risk import RiskConfig, audit, breaker
from areview.risk.bands import assess
from areview.risk.factors import VerificationEvidence
from areview.risk.gate import StaleAssessment, run_gate
from areview.runner import ReviewRunner, RunRequest
from areview.sandbox.tester import FunctionalTester
from areview.schema.result import Incomplete, IncompleteReason
from areview.store import Job, Store
from areview.tester.after_review import verify_after_review
from areview.wiki import WikiConfig

log = logging.getLogger(__name__)

RequestHook = Callable[[Job, RunRequest], RunRequest]
# "paths": flows chosen by changed paths run before the review. "analysis": the review
# runs first and what it observed also selects flows. "model": the same, plus the
# model-assisted selector may add flows the target branch approved for it.
FLOW_SELECTION = ("paths", "analysis", "model")


@dataclass
class JobOutcome:
    job_id: int
    status: str  # "posted" | "shadow" | "clean" | "skipped" | "incomplete" | "converged" | "failed"
    round: int | None = None


class Worker:
    def __init__(
        self,
        store: Store,
        github_factory: Callable[[int | None], GitHub],
        checkout_provider: CheckoutProvider,
        runner: ReviewRunner,
        poster_factory: Callable[[GitHub], Poster],
        make_runner_request: RequestHook | None = None,
        mode: str = "agent",
        *,
        risk: RiskConfig | None = None,
        wiki: WikiConfig | None = None,
        tester: FunctionalTester | None = None,
        artifacts_dir: Path | None = None,
        profiles: tuple[str, ...] = (),
        flow_selection: str = "paths",
    ) -> None:
        self.store = store
        self.github_factory = github_factory
        self.checkout = checkout_provider
        self.runner = runner
        self.poster_factory = poster_factory
        self.make_runner_request = make_runner_request
        self.mode = mode
        self.risk = risk
        self.wiki = wiki
        self.tester = tester
        self.artifacts_dir = artifacts_dir
        self.profiles = profiles
        if tester is not None and artifacts_dir is None:
            raise ValueError("functional tester requires a private artifact directory")
        if flow_selection not in FLOW_SELECTION:
            raise ValueError(f"flow selection must be one of {FLOW_SELECTION}")
        if flow_selection != "paths" and tester is None:
            raise ValueError(f"flow selection {flow_selection!r} needs the functional tester")
        if flow_selection == "model" and mode != "agent":
            raise ValueError("model-assisted flow selection needs agent mode")
        self.flow_selection = flow_selection

    def run_once(self) -> JobOutcome | None:
        job = self.store.claim(("review", "risk") if self.risk is not None else ("review",))
        if job is None:
            return None
        poster: Poster | None = None
        path: Path | None = None
        try:
            gh = self.github_factory(job.installation_id)
            poster = self.poster_factory(gh)
            risk_only = job.kind == "risk"
            if self.risk is not None and not self._current(job, gh):
                raise StaleAssessment("pull request head changed or is no longer reviewable")
            if not risk_only and convergence.already_reviewed(
                self.store, job.repo, job.pr, job.head_sha
            ):
                self.store.finish(job.id, "done")
                return JobOutcome(job.id, "skipped")
            path = self.checkout.prepare(
                job.repo, job.pr, job.base_sha, job.head_sha, job.installation_id
            )
            repo = Repo(path)
            if risk_only:
                prev = audit.latest_gate(self.store, job.repo, job.pr, job.head_sha)
                raw = prev["inputs"]["inputs"].get("evidence") if prev else None
                evidence = VerificationEvidence(**raw) if isinstance(raw, dict) else None
                self._gate(job, repo, gh, evidence)
                self.store.finish(job.id, "done")
                return JobOutcome(job.id, "risk")
            plan = convergence.plan_round(
                self.store,
                job.repo,
                job.pr,
                job.base_sha,
                job.head_sha,
                repo.is_ancestor,
            )
            if not plan.post_findings:
                self._gate(job, repo, gh)
                if str(gh.get_pull(job.repo, job.pr)["head"]["sha"]) != job.head_sha:
                    raise StaleAssessment("pull request head changed")
                poster.post_rethink(job.repo, job.pr, job.head_sha)
                self.store.record_review(
                    job.repo,
                    job.pr,
                    plan.round,
                    job.base_sha,
                    job.head_sha,
                    "converged",
                    convergence.converged_result(plan.round),
                )
                self.store.finish(job.id, "done")
                return JobOutcome(job.id, "converged", plan.round)
            req = RunRequest(
                checkout=path,
                base=plan.diff_base,
                head=job.head_sha,
                mode=self.mode,
                pr_description=str(job.payload.get("pr_body", "")),
                trusted_base=job.base_sha,
                profiles=self.profiles,
                prior_posted=plan.prior_posted,
                extra={
                    "repo": job.repo,
                    "pr": job.pr,
                    "pr_base": job.base_sha,
                    "round": plan.round,
                    "incremental": plan.incremental,
                    "author": job.payload.get("author", ""),
                    "head_ref": job.payload.get("head_ref", ""),
                },
            )
            if self.make_runner_request is not None:
                req = self.make_runner_request(job, req)
            retained = self._artifact_directory(job)
            if self.flow_selection == "paths" or self.tester is None or retained is None:
                run = self._test_then_review(gh, repo, job, req, path, retained)
            else:
                run = self._review_then_test(gh, repo, job, req, path, retained, self.tester)
            if retained is not None:
                run.save(retained)
            outcome = poster.post(
                job.repo, job.pr, job.base_sha, job.head_sha, plan.round, run, path
            )
            if retained is not None and outcome.review_id is not None:
                self.store.record_review_artifacts(outcome.review_id, str(retained))
            self.store.finish(job.id, "done")
            return JobOutcome(job.id, outcome.status, plan.round)
        except StaleAssessment:
            self.store.finish(job.id, "done")
            return JobOutcome(job.id, "skipped")
        except Exception as e:  # noqa: BLE001 - any failure must surface as "review incomplete" (D13)
            error = f"{type(e).__name__}: {e}"
            log.exception("review job %s failed", job.id)
            self.store.finish(job.id, "failed", error[:4000])
            if poster is not None:
                try:
                    poster.incomplete(job.repo, job.head_sha, "worker_error", type(e).__name__)
                except Exception:  # noqa: BLE001 - nothing more we can report
                    log.exception("could not post the incomplete check run for job %s", job.id)
            return JobOutcome(job.id, "failed")
        finally:
            if path is not None:
                try:
                    self.checkout.release(path)
                except Exception:  # noqa: BLE001
                    log.exception("could not release checkout %s", path)

    def _test_then_review(
        self,
        gh: GitHub,
        repo: Repo,
        job: Job,
        req: RunRequest,
        path: Path,
        retained: Path | None,
    ) -> ReviewRun:
        """Flows chosen by changed paths run first; their findings enter the review."""
        tested = (
            self.tester.run(path, job.base_sha, job.head_sha, retained)
            if (self.tester is not None and retained is not None)
            else None
        )
        effort = self._gate(job, repo, gh, tested.evidence if tested else None)
        if effort is not None:
            req = replace(req, analyze_effort=effort)
        if tested is not None:
            req = replace(req, external_findings=(*req.external_findings, *tested.findings))
        if tested is not None and tested.incomplete:
            return ReviewRun(Incomplete(IncompleteReason.BRANCH_FAILED, tested.incomplete))
        return self._review(gh, repo, job, req)

    def _review_then_test(
        self,
        gh: GitHub,
        repo: Repo,
        job: Job,
        req: RunRequest,
        path: Path,
        retained: Path,
        tester: FunctionalTester,
    ) -> ReviewRun:
        """Review first, so observed behaviour and the selector can add approved flows.
        The risk check is published without test evidence for the review's effort
        level, then updated with the evidence once the flows have run."""
        effort = self._gate(job, repo, gh)
        if effort is not None:
            req = replace(req, analyze_effort=effort)
        req = replace(req, select_flows=self.flow_selection == "model")
        run, tested = verify_after_review(
            self._review(gh, repo, job, req),
            repo,
            req.base,
            req.head,
            lambda observed, picked: tester.run(
                path,
                job.base_sha,
                job.head_sha,
                retained,
                suspected=observed,
                picked=picked,
            ),
            prior_posted=req.prior_posted,
            max_findings=req.max_findings,
        )
        self._gate(job, repo, gh, tested.evidence)
        return run

    def _gate(
        self, job: Job, repo: Repo, gh: GitHub, evidence: VerificationEvidence | None = None
    ) -> str | None:
        if self.risk is None:
            return None
        trip = breaker.check(job.repo, breaker.StoreCounts(self.store), self.risk)
        assessment = assess(repo, job.base_sha, job.head_sha, self.risk, evidence, trip)
        run_gate(gh, job.repo, job.pr, assessment, self.risk, self.store)
        return assessment.effort

    def _current(self, job: Job, gh: GitHub) -> bool:
        pull = gh.get_pull(job.repo, job.pr)
        if pull.get("state") == "closed" or pull.get("draft"):
            return False
        head = str(pull["head"]["sha"])
        if head == job.head_sha:
            return True
        # Deliveries can arrive out of order. A stale event may have superseded
        # a queued review, so restore work for GitHub's actual current head.
        if job.kind == "review" and not convergence.already_reviewed(
            self.store, job.repo, job.pr, head
        ):
            self.store.enqueue(
                job.repo,
                job.pr,
                head,
                str(pull["base"]["sha"]),
                installation_id=job.installation_id,
                payload={
                    **job.payload,
                    "pr_body": pull.get("body") or "",
                    "head_ref": pull["head"].get("ref", ""),
                },
            )
        return False

    def _artifact_directory(self, job: Job) -> Path | None:
        if self.artifacts_dir is None:
            return None
        self.artifacts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return Path(tempfile.mkdtemp(prefix=f"job-{job.id}-", dir=self.artifacts_dir.resolve()))

    def _review(self, gh: GitHub, repo: Repo, job: Job, req: RunRequest) -> ReviewRun:
        if req.mode != "agent" or self.wiki is None:
            return self.runner.run(req)
        if self.wiki.tickets and isinstance(gh, HttpGitHub):
            from areview.wiki.tickets import GitHubIssueSource, TicketTools, http_issue_fetcher

            source = GitHubIssueSource(gh, http_issue_fetcher(gh), allow_cross_repo=False)
            req = replace(
                req, linked_tickets=TicketTools(source, job.repo, job.pr).linked_tickets({})
            )
        if not self.wiki.enabled:
            return self.runner.run(req)

        from areview.wiki.store import WikiStore
        from areview.wiki.tools import write_review_snapshot

        changed = repo.git("diff", "--name-only", "-z", req.base, req.head, "--")
        with tempfile.TemporaryDirectory(prefix="areview-wiki-") as work:
            snapshot = Path(work) / "wiki.json"
            write_review_snapshot(
                WikiStore(self.store), job.repo, set(changed.split("\0")) - {""}, snapshot
            )
            return self.runner.run(replace(req, wiki_snapshot=snapshot))

    def run_forever(self, poll_interval: float = 2.0) -> None:
        while True:
            if self.run_once() is None:
                time.sleep(poll_interval)

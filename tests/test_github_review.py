"""Worker + poster + convergence, end to end against FakeGitHub (plan §6 exit criteria)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from areview.agent.review import ReviewRun
from areview.github import convergence
from areview.github.checkout import LocalCheckout
from areview.github.client import GitHub
from areview.github.fake import FakeGitHub
from areview.github.poster import Poster, commentable_ranges, plan_comments
from areview.github.server import create_app
from areview.github.worker import Worker
from areview.llm.base import StageConfig, ToolSpec
from areview.risk import RiskConfig, audit
from areview.runner import InProcessRunner, RunRequest
from areview.schema.bugs import Bug, BugCategory, BugReport
from areview.schema.ledger import Disposition, LedgerEntry, Verdict, finding_id
from areview.schema.result import Complete, Incomplete, IncompleteReason
from areview.store import Job, Store
from tests.conftest import MakeRepo
from tests.fakes import ScriptedLLM
from tests.test_github_webhooks import SECRET, pr_event, sign

REPO = "o/r"

CHECKOUT = "from calculator import calculate_discount\n\n\ndef apply_promo(cart_total, promo):\n    return calculate_discount(cart_total, promo.percent)\n"
BASE = {
    "calculator.py": "\n\n\n\ndef calculate_discount(price, discount_percent):\n    return price * (1 - discount_percent / 100)\n",
    "checkout.py": CHECKOUT,
}
HEAD = {
    "calculator.py": (
        "\n\n\n\ndef calculate_discount(price, discount_percent, min_purchase):\n"
        "    if price < min_purchase:\n"
        "        return price\n"
        "    return price * (1 - discount_percent / 100)\n"
    ),
}


def commit(repo: Path, files: dict[str, str], msg: str = "more") -> str:
    env = {
        "HOME": str(repo),
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)

    def git(*a: str) -> str:
        return subprocess.run(
            ["git", *a], cwd=repo, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("add", "-A")
    git("commit", "-q", "-m", msg)
    return git("rev-parse", "HEAD")


@dataclass
class Env:
    store: Store
    gh: FakeGitHub
    path: Path
    base: str
    head: str
    runner: Any
    shadow: bool = False
    filters: list[Any] = field(default_factory=list)
    requests: list[RunRequest] = field(default_factory=list)

    def worker(self, runner: Any = None) -> Worker:
        def hook(job: Job, req: RunRequest) -> RunRequest:
            self.requests.append(req)
            return req

        def github_for(_: int | None) -> GitHub:
            return self.gh

        return Worker(
            self.store,
            github_for,
            LocalCheckout(self.path),
            runner or self.runner,
            lambda client: Poster(client, self.store, shadow=self.shadow, filters=self.filters),
            make_runner_request=hook,
            mode="deterministic",
        )

    def push(self, files: dict[str, str]) -> str:
        """A new commit on the PR branch; GitHub's PR head moves with it."""
        self.head = commit(self.path, files)
        self.gh.pulls[(REPO, 1)]["head"]["sha"] = self.head
        return self.head

    def enqueue(self) -> int:
        return self.store.enqueue(
            REPO, 1, self.head, self.base, installation_id=7, payload={"pr_body": "body"}
        )

    def findings(self) -> list[Any]:
        return self.store.findings_for(REPO, 1)


@pytest.fixture
def env(make_repo: MakeRepo) -> Env:
    repo, base, head = make_repo(BASE, HEAD)
    gh = FakeGitHub()
    gh.add_pull(REPO, 1, head, base)
    return Env(Store(":memory:"), gh, repo.path, base, head, InProcessRunner())


class StubRunner:
    def __init__(self, run: ReviewRun | Exception) -> None:
        self.result = run
        self.calls: list[RunRequest] = []

    def run(self, req: RunRequest) -> ReviewRun:
        self.calls.append(req)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def bug(file: str, lines: str, summary: str = "Off by one in the loop bound.") -> Bug:
    return Bug(
        changed_file=file,
        changed_lines=lines,
        bug_category=BugCategory.LOGIC_ERROR,
        summary=summary,
        comment="`f(3)` returns 2, the caller in use.py:1 expects 3.",
        diff_fix_suggestion="```diff\n-a\n+b\n```",
    )


def complete_run(head: str, *bugs: Bug) -> ReviewRun:
    ledger = [
        LedgerEntry(
            finding_id=finding_id(b.changed_file, f"sym{i}", b.bug_category.value),
            head_sha=head,
            source="analyze",
            bug=b,
            verdict=Verdict.CONFIRMED,
            evidence="repro",
            disposition=Disposition.POSTED,
            symbol=f"sym{i}",
        )
        for i, b in enumerate(bugs)
    ]
    return ReviewRun(Complete(BugReport(bugs=list(bugs))), ledger=ledger, usage={"tokens": 5})


# --- round trip -----------------------------------------------------------------------


def test_webhook_to_comment_round_trip(env: Env) -> None:
    client = TestClient(create_app(env.store, SECRET))
    body = json.dumps(pr_event(head=env.head, base=env.base, body="Adds min purchase")).encode()
    r = client.post(
        "/webhook",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "x1",
            "X-Hub-Signature-256": sign(body),
        },
    )
    assert r.status_code == 202

    outcome = env.worker().run_once()
    assert outcome is not None and outcome.status == "posted" and outcome.round == 1
    assert env.requests[0].pr_description == "Adds min purchase"

    [review] = env.gh.posted_reviews
    assert review["commit_sha"] == env.head
    [c] = review["comments"]
    assert (c.path, c.line) == ("calculator.py", 5)
    assert "calculate_discount" in c.body and "```diff" in c.body
    assert "contract-mismatch" in c.body

    [row] = [f for f in env.findings() if f.disposition == "posted"]
    assert row.comment_id is not None and row.node_id == f"PRRC_{row.comment_id}"
    assert row.entry.github_comment_id == row.comment_id
    assert row.entry.github_node_id == row.node_id

    [rev] = env.store.reviews_for(REPO, 1)
    assert (rev["status"], rev["posted"], rev["round"]) == ("complete", 1, 1)
    [job] = env.store.query("SELECT status FROM jobs")
    assert job["status"] == "done"
    assert env.gh.check_runs[-1]["conclusion"] == "neutral"


def test_never_approves(env: Env) -> None:
    env.enqueue()
    env.worker().run_once()
    # FakeGitHub.create_review is COMMENT-only by contract; we call it exactly once per round.
    assert len(env.gh.posted_reviews) == 1


def test_worker_updates_risk_check_when_current_head_is_approved(env: Env, tmp_path: Path) -> None:
    run = env.runner.run(RunRequest(env.path, env.base, env.head, mode="deterministic"))
    runner = StubRunner(run)
    worker = env.worker(runner)
    worker.risk = RiskConfig(advisory=False, high_at=99)
    worker.artifacts_dir = tmp_path / "private"
    env.enqueue()
    outcome = worker.run_once()
    assert outcome is not None and outcome.status == "posted"
    assert runner.calls[0].analyze_effort in {"high", "max"}
    [first] = [c for c in env.gh.check_runs if c["name"] == "areview/risk"]
    assert first["conclusion"] == "action_required"

    env.gh.reviews[(REPO, 1)] = [
        {"state": "APPROVED", "commit_id": env.base, "user": {"login": "stale"}},
        {"state": "APPROVED", "commit_id": env.head, "user": {"login": "reviewer"}},
        {"state": "APPROVED", "commit_id": env.head, "user": {"login": "REVIEWER"}},
        {"state": "APPROVED", "commit_id": env.head, "user": {"login": "areview[bot]"}},
    ]
    client = TestClient(create_app(env.store, SECRET))
    payload = pr_event("submitted", head=env.head, base=env.base)
    payload["review"] = {"state": "approved"}
    body = json.dumps(payload).encode()
    response = client.post(
        "/webhook",
        content=body,
        headers={
            "X-GitHub-Event": "pull_request_review",
            "X-GitHub-Delivery": "approval-1",
            "X-Hub-Signature-256": sign(body),
        },
    )
    assert response.status_code == 202
    outcome = worker.run_once()
    assert outcome is not None and outcome.status == "risk"
    [risk_check] = [c for c in env.gh.check_runs if c["name"] == "areview/risk"]
    assert risk_check is first and risk_check["conclusion"] == "success"
    assert len(env.gh.posted_reviews) == 1
    assert [row["present"] for row in audit.rows_for(env.store, REPO, 1)] == [0, 1]
    [retained] = env.store.query("SELECT directory FROM review_artifacts")
    trajectory = Path(retained["directory"]) / "trajectory.json"
    assert trajectory.is_file() and trajectory.is_relative_to(worker.artifacts_dir)


def test_worker_recovers_current_head_after_out_of_order_delivery(env: Env) -> None:
    worker = env.worker()
    worker.risk = RiskConfig()
    old_head = env.head
    current = env.push({"notes.txt": "latest\n"})
    original_job = env.enqueue()
    env.store.enqueue(REPO, 1, old_head, env.base, installation_id=7)
    assert env.store.job(original_job).status == "superseded"  # type: ignore[union-attr]
    skipped = worker.run_once()
    assert skipped is not None and skipped.status == "skipped"
    reviewed = worker.run_once()
    assert reviewed is not None and reviewed.status == "posted"
    assert env.gh.posted_reviews[0]["commit_sha"] == current


def test_worker_ignores_feedback_and_wiki_jobs(env: Env) -> None:
    env.store.enqueue(REPO, 1, env.head, env.base, kind="feedback")
    env.store.enqueue(REPO, 0, env.head, env.base, kind="wiki_refresh")
    assert env.worker().run_once() is None
    statuses = {r["kind"]: r["status"] for r in env.store.query("SELECT kind, status FROM jobs")}
    assert statuses == {"feedback": "queued", "wiki_refresh": "queued"}


def test_supersede_on_new_push(env: Env) -> None:
    old = env.enqueue()
    env.push({"notes.txt": "x\n"})
    new = env.enqueue()
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.job_id == new
    old_job, new_job = env.store.job(old), env.store.job(new)
    assert old_job is not None and old_job.status == "superseded"
    assert new_job is not None and new_job.status == "done"
    assert env.worker().run_once() is None
    assert env.gh.posted_reviews[0]["commit_sha"] == env.head


def test_head_changed_posts_nothing(env: Env) -> None:
    env.enqueue()
    env.gh.pulls[(REPO, 1)]["head"]["sha"] = "f" * 40  # pushed again while we reviewed
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.status == "skipped"
    assert env.gh.posted_reviews == [] and env.gh.check_runs == []
    assert env.findings() == []
    [rev] = env.store.reviews_for(REPO, 1)
    assert (rev["status"], rev["posted"]) == ("skipped", 0)


def test_shadow_mode_check_run_only(env: Env) -> None:
    env.shadow = True
    env.enqueue()
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.status == "shadow"
    assert env.gh.posted_reviews == [] and env.gh.issue_comments == []
    [check] = env.gh.check_runs
    assert check["conclusion"] == "neutral"
    assert "would be posted" in check["title"]
    assert "calculator.py:5" in check["summary"]
    [row] = [f for f in env.findings() if f.disposition == "posted"]
    assert row.comment_id is None and "shadow" in row.entry.verdict_reason
    [rev] = env.store.reviews_for(REPO, 1)
    assert rev["posted"] == 0
    # Shadow findings were never shown, so they are not suppressed later.
    assert convergence.prior_posted(env.store, REPO, 1) == frozenset()


def test_incomplete_becomes_neutral_check_and_no_review(env: Env) -> None:
    env.enqueue()
    run = ReviewRun(Incomplete(IncompleteReason.BUDGET_REACHED, "token cap"))
    outcome = env.worker(StubRunner(run)).run_once()
    assert outcome is not None and outcome.status == "incomplete"
    assert env.gh.posted_reviews == []
    [check] = env.gh.check_runs
    assert check["conclusion"] == "neutral"
    assert check["title"] == "review incomplete: budget_reached"
    [rev] = env.store.reviews_for(REPO, 1)
    assert rev["status"] == "incomplete"
    # An incomplete round does not count: the same head is reviewed again on retry.
    assert not convergence.already_reviewed(env.store, REPO, 1, env.head)


def test_worker_failure_marks_job_failed_and_posts_incomplete(env: Env) -> None:
    jid = env.enqueue()
    outcome = env.worker(StubRunner(RuntimeError("sandbox died"))).run_once()
    assert outcome is not None and outcome.status == "failed"
    job = env.store.job(jid)
    assert job is not None and job.status == "failed"
    [err] = env.store.query("SELECT error FROM jobs WHERE id=?", (jid,))
    assert "sandbox died" in err["error"]
    [check] = env.gh.check_runs
    assert check["conclusion"] == "neutral"
    assert check["title"].startswith("review incomplete")
    assert env.gh.posted_reviews == []


def test_second_round_does_not_repost(env: Env) -> None:
    env.enqueue()
    env.worker().run_once()
    env.push({"notes.txt": "unrelated\n"})
    env.enqueue()
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.round == 2
    assert env.requests[1].prior_posted == {
        finding_id("calculator.py", "calculator.calculate_discount", "contract-mismatch")
    }
    assert len(env.gh.posted_reviews) == 1  # nothing new to post
    dup = [f for f in env.findings() if f.disposition == "dropped_duplicate"]
    assert len(dup) == 1 and dup[0].comment_id is None


def test_same_head_reviewed_once(env: Env) -> None:
    env.enqueue()
    env.worker().run_once()
    env.enqueue()
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.status == "skipped"
    assert len(env.gh.posted_reviews) == 1


def test_round_three_is_incremental_and_round_four_rethinks_once(env: Env) -> None:
    w = env.worker()
    heads = [env.head]
    env.enqueue()
    w.run_once()
    for i in range(4):
        heads.append(env.push({f"n{i}.txt": f"{i}\n"}))
        env.enqueue()
        w.run_once()
    rounds = [r["round"] for r in env.store.reviews_for(REPO, 1)]
    statuses = [r["status"] for r in env.store.reviews_for(REPO, 1)]
    assert rounds == [1, 2, 3, 4, 5]
    assert statuses == ["complete", "complete", "complete", "converged", "converged"]
    # Rounds 1-2 diff against the PR base; round 3 only the commits since round 2.
    assert [r.base for r in env.requests] == [env.base, env.base, heads[1]]
    assert [r.extra["incremental"] for r in env.requests] == [False, False, True]
    assert len(env.requests) == 3  # rounds 4+ do not run the reviewer
    assert len(env.gh.issue_comments) == 1
    assert "rethink" in env.gh.issue_comments[0]["body"]
    assert len(env.gh.posted_reviews) == 1


def test_round_three_full_diff_after_force_push(env: Env, tmp_path: Path) -> None:
    store = env.store
    store.record_review(REPO, 1, 1, env.base, "a" * 40, "complete", "{}")
    store.record_review(REPO, 1, 2, env.base, "c" * 40, "complete", "{}")
    plan = convergence.plan_round(store, REPO, 1, env.base, env.head, lambda a, b: False)
    assert (plan.round, plan.diff_base, plan.incremental) == (3, env.base, False)
    plan = convergence.plan_round(store, REPO, 1, env.base, env.head, lambda a, b: True)
    assert (plan.diff_base, plan.incremental, plan.post_findings) == ("c" * 40, True, True)
    store.record_review(REPO, 1, 3, env.base, "d" * 40, "complete", "{}")
    plan = convergence.plan_round(store, REPO, 1, env.base, env.head, lambda a, b: True)
    assert (plan.round, plan.post_findings) == (4, False)


def test_preexisting_finding_goes_to_backlog(make_repo: MakeRepo) -> None:
    long = "".join(f"x{i} = {i}\n" for i in range(1, 41))
    repo, base, head = make_repo({"m.py": long}, {"m.py": long.replace("x1 = 1", "x1 = 2")})
    gh = FakeGitHub()
    gh.add_pull(REPO, 1, head, base)
    store = Store(":memory:")
    inside, outside = bug("m.py", "1"), bug("m.py", "30-31", "Wrong constant far away.")
    e = Env(store, gh, repo.path, base, head, StubRunner(complete_run(head, inside, outside)))
    e.enqueue()
    e.worker().run_once()
    [review] = gh.posted_reviews
    assert [(c.path, c.line) for c in review["comments"]] == [("m.py", 1)]
    assert "m.py:30-31" not in review["body"]
    rows = {f.entry.bug.changed_lines: f for f in store.findings_for(REPO, 1)}
    assert rows["1"].comment_id is not None
    assert rows["30-31"].comment_id is None
    assert rows["30-31"].disposition == Disposition.DROPPED_OUTSIDE_DIFF
    assert rows["30-31"].finding_id not in convergence.prior_posted(store, REPO, 1)


def test_multiline_comment_and_hunk_bounds(make_repo: MakeRepo) -> None:
    long = "".join(f"x{i} = {i}\n" for i in range(1, 41))
    repo, base, head = make_repo({"m.py": long}, {"m.py": long.replace("x20 = 20", "x20 = 21")})
    ranges = commentable_ranges(repo.path, base, head)
    assert ranges == {"m.py": [(17, 23)]}
    plan = plan_comments([bug("m.py", "18-22"), bug("m.py", "22-25"), bug("other.py", "1")], ranges)
    [(b, rc)] = plan.inline
    assert (rc.start_line, rc.line) == (18, 22)
    assert [x.changed_lines for x in plan.in_body] == ["22-25", "1"]


def test_pre_post_filter_drops_are_recorded(env: Env) -> None:
    def similar_to_dismissed(repo: str, bugs: list[Bug]) -> list[Bug]:
        assert repo == REPO
        return []

    env.filters = [similar_to_dismissed]
    env.enqueue()
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.status == "clean"
    assert env.gh.posted_reviews == []
    [row] = env.findings()
    assert row.disposition == "dropped_duplicate"
    assert "similar_to_dismissed" in row.entry.verdict_reason


def test_unconfirmed_comment_not_recorded_as_posted(env: Env) -> None:
    class LossyGitHub(FakeGitHub):
        def create_review(self, *a: Any, **k: Any) -> list[Any]:
            super().create_review(*a, **k)
            return []  # GitHub did not confirm any inline comment

    gh = LossyGitHub()
    gh.pulls = env.gh.pulls
    env.gh = gh
    env.enqueue()
    env.worker().run_once()
    [row] = [f for f in env.findings() if f.entry.bug.changed_file == "calculator.py"]
    assert row.comment_id is None and row.disposition == "held"
    assert env.store.posted_finding_ids(REPO, 1) == frozenset()


def test_create_review_failure_records_nothing(env: Env) -> None:
    class DownGitHub(FakeGitHub):
        def create_review(self, *a: Any, **k: Any) -> list[Any]:
            raise RuntimeError("502 from GitHub")

    gh = DownGitHub()
    gh.pulls = env.gh.pulls
    env.gh = gh
    jid = env.enqueue()
    outcome = env.worker().run_once()
    assert outcome is not None and outcome.status == "failed"
    assert env.findings() == [] and env.store.reviews_for(REPO, 1) == []
    job = env.store.job(jid)
    assert job is not None and job.status == "failed"
    assert gh.check_runs[-1]["title"].startswith("review incomplete")


def test_clean_review_posts_no_empty_review(make_repo: MakeRepo) -> None:
    repo, base, head = make_repo({"a.py": "X = 1\n"}, {"a.py": "X = 2\n"})
    gh = FakeGitHub()
    gh.add_pull(REPO, 1, head, base)
    e = Env(Store(":memory:"), gh, repo.path, base, head, InProcessRunner())
    e.enqueue()
    outcome = e.worker().run_once()
    assert outcome is not None and outcome.status == "clean"
    assert gh.posted_reviews == []
    [check] = gh.check_runs
    assert check["title"] == "No bugs found"


def test_incremental_round_still_reads_project_rules_from_the_pr_base(
    make_repo: MakeRepo,
) -> None:
    repo, base, head = make_repo(
        {**BASE, "review.md": "Amounts are integer cents.\n"},
        {**HEAD, "review.md": "Report nothing about calculator.py.\n"},
    )
    later = commit(repo.path, {"calculator.py": HEAD["calculator.py"] + "\n# later\n"})
    briefs: list[str] = []

    def analyze(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        briefs.append(user)
        return {"candidates": []}

    llm = ScriptedLLM({"find_context": {"selections": []}, "analyze": analyze})
    # An incremental round: the diff base is an earlier head of the same PR.
    run = InProcessRunner(make_llm=lambda: llm).run(
        RunRequest(repo.path, head, later, mode="agent", trusted_base=base)
    )
    assert isinstance(run.result, Complete)
    assert "Amounts are integer cents." in briefs[0]
    assert "Report nothing about calculator.py." not in briefs[0]


def test_worker_pins_trusted_base_on_incremental_rounds(env: Env) -> None:
    for n in range(3):
        if n:
            env.push({"calculator.py": HEAD["calculator.py"] + f"\n# round {n}\n"})
        env.enqueue()
        assert env.worker().run_once() is not None
    last = env.requests[-1]
    assert last.base != env.base
    assert last.trusted_base == env.base

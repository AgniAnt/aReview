from __future__ import annotations

from pathlib import Path

from areview.feedback.embed import HashingEmbedder
from areview.feedback.processor import FeedbackProcessor
from areview.github.fake import FakeGitHub
from areview.impact.git import Repo
from areview.store import Job, Store
from tests.fakes import ScriptedLLM
from tests.test_feedback_support import REPO, GitRepo, bug, post

BASE = "".join(f"line{i}\n" for i in range(1, 11))


def _proc(
    store: Store, gh: FakeGitHub, repo: Repo | None = None, **kw: object
) -> FeedbackProcessor:
    def repo_for(job: Job) -> Repo:
        if repo is None:
            raise AssertionError("repo not needed")
        return repo

    return FeedbackProcessor(store, lambda job: gh, repo_for, **kw)  # type: ignore[arg-type]


def test_claims_only_feedback_jobs() -> None:
    store = Store(":memory:")
    review_job = store.enqueue(REPO, 1, "h", "b", kind="review")
    other = store.enqueue(REPO, 1, "h", "b", kind="tester")
    proc = _proc(store, FakeGitHub())
    assert proc.run_once() is None
    assert store.job(review_job).status == "queued"  # type: ignore[union-attr]
    assert store.job(other).status == "queued"  # type: ignore[union-attr]


def test_synchronize_marks_addressed_and_labels_fixed(tmp_path: Path) -> None:
    g = GitRepo(tmp_path)
    head = g.commit({"a.py": BASE})
    store = Store(":memory:")
    post(store, bug(lines="4"), head=head, comment_id=10)
    post(store, bug(lines="9"), head=head, comment_id=11)
    new = g.commit({"a.py": BASE.replace("line4\n", "fixed\n")})
    gh = FakeGitHub()
    gh.review_comments[(REPO, 1)] = [
        {"id": 12, "body": "false positive", "user": {"login": "dev"}, "in_reply_to_id": 11}
    ]
    job_id = store.enqueue(
        REPO, 1, new, "b", kind="feedback", payload={"before": head, "after": new}
    )
    report = _proc(store, gh, g.repo, embedder=HashingEmbedder()).run_once()
    assert report is not None and report.job_id == job_id
    assert [a.addressed for a in report.addressed] == [True, False]
    rows = store.findings_for(REPO, 1)
    assert [r.outcome for r in rows] == ["fixed", "wrong"]
    assert report.indexed == 2
    assert store.job(job_id).status == "done"  # type: ignore[union-attr]


def test_comment_event_labels_with_model() -> None:
    store = Store(":memory:")
    post(store, bug(), head="h1", comment_id=10)
    gh = FakeGitHub()
    gh.review_comments[(REPO, 1)] = [
        {"id": 12, "body": "hmm, maybe later", "user": {"login": "dev"}, "in_reply_to_id": 10}
    ]
    llm = ScriptedLLM({"label_outcome": {"outcome": "doesnt_matter", "reason": "later"}})
    store.enqueue(
        REPO, 1, "", "", kind="feedback", payload={"event": "pull_request_review_comment"}
    )
    report = _proc(store, gh, llm=llm).run_once()
    assert report is not None and report.addressed == []
    assert store.findings_for(REPO, 1)[0].outcome == "doesnt_matter"


def test_failed_job_is_marked_failed() -> None:
    store = Store(":memory:")
    post(store, bug(), head="h1", comment_id=10)
    job_id = store.enqueue(REPO, 1, "h2", "b", kind="feedback", payload={"after": "h2"})
    report = _proc(store, FakeGitHub()).run_once()  # repo_for raises
    assert report is not None and report.labels == []
    job = store.job(job_id)
    assert (
        job is not None
        and job.status == "failed"
        and "AssertionError" in (job.payload and "" or "AssertionError")
    )
    err = store.query("SELECT error FROM jobs WHERE id=?", (job_id,))[0]["error"]
    assert err.startswith("AssertionError")

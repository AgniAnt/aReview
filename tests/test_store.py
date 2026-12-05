from __future__ import annotations

from areview.github.client import ReviewComment
from areview.github.fake import FakeGitHub
from areview.schema.bugs import Bug, BugCategory
from areview.schema.ledger import Disposition, LedgerEntry, Verdict, finding_id
from areview.store import Store


def _entry(head: str = "h1") -> LedgerEntry:
    bug = Bug(
        changed_file="a.py",
        changed_lines="3",
        bug_category=BugCategory.LOGIC_ERROR,
        summary="s",
        comment="a.py:3 breaks",
        diff_fix_suggestion="```diff\n-a\n+b\n```",
    )
    return LedgerEntry(
        finding_id=finding_id("a.py", "m.f", "logic-error"),
        head_sha=head,
        source="analyze",
        bug=bug,
        verdict=Verdict.CONFIRMED,
        disposition=Disposition.POSTED,
        symbol="m.f",
    )


def test_jobs_supersede_and_claim() -> None:
    s = Store(":memory:")
    a = s.enqueue("o/r", 1, "h1", "b")
    b = s.enqueue("o/r", 1, "h2", "b")
    assert s.job(a).status == "superseded"  # type: ignore[union-attr]
    job = s.claim()
    assert job is not None and job.id == b and job.status == "running" and job.attempts == 1
    assert s.claim() is None
    s.finish(b, "done")
    assert s.job(b).status == "done"  # type: ignore[union-attr]


def test_deliveries_dedupe() -> None:
    s = Store(":memory:")
    assert not s.seen_delivery("d1", "pull_request")
    assert s.seen_delivery("d1", "pull_request")


def test_findings_ledger(tmp_path) -> None:  # type: ignore[no-untyped-def]
    s = Store(tmp_path / "db.sqlite")
    rid = s.record_review("o/r", 1, 1, "b", "h1", "complete", '{"bugs": []}')
    fid = s.record_finding("o/r", 1, rid, _entry(), comment_id=55, node_id="N55")
    s.record_finding("o/r", 1, rid, _entry())
    assert s.posted_finding_ids("o/r", 1) == {_entry().finding_id}
    row = s.finding_by_comment(55)
    assert row is not None and row.entry.symbol == "m.f"
    s.update_finding(fid, outcome="fixed", outcome_source="reply")
    assert s.findings_for("o/r", 1)[0].outcome == "fixed"


def test_fake_github_records_review() -> None:
    gh = FakeGitHub()
    gh.add_pull("o/r", 1, "h", "b")
    posted = gh.create_review("o/r", 1, "h", "body", [ReviewComment("a.py", 3, "x", start_line=1)])
    assert posted[0].node_id.startswith("PRRC_")
    assert ReviewComment("a.py", 3, "x", start_line=1).to_api()["start_line"] == 1
    assert gh.list_review_comments("o/r", 1)[0]["id"] == posted[0].id

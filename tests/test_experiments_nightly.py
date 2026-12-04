from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from areview.cli import main
from areview.experiments import nightly_batch
from areview.experiments.nightly import LABEL, ledger_candidates, predates_base, run_nightly
from areview.github.fake import FakeGitHub
from areview.impact.git import Repo
from areview.schema.bugs import Bug, BugCategory
from areview.schema.ledger import Disposition, LedgerEntry, Verdict
from areview.store import Store
from tests.conftest import MakeRepo

REPO = "owner/project"


@pytest.fixture
def backlog(make_repo: MakeRepo, tmp_path: Path) -> tuple[Store, Repo, str, str]:
    checkout, base, head = make_repo(
        {"settings.py": "limit = 1\nport = 80\n"},
        {"settings.py": "limit = 1\nport = 8080\n"},
    )
    store = Store(tmp_path / "reviews.db")
    review = store.record_review(REPO, 42, 1, base, head, "complete", '{"bugs":[]}')
    old = LedgerEntry(
        finding_id="old",
        head_sha=head,
        source="analyze",
        bug=Bug(
            changed_file="settings.py",
            changed_lines="1",
            bug_category=BugCategory.LOGIC_ERROR,
            summary="Limit is too low",
            comment="settings.py:1 rejects a valid limit.",
            diff_fix_suggestion="```diff\n-limit = 1\n+limit = 2\n```",
        ),
        verdict=Verdict.CONFIRMED,
        disposition=Disposition.DROPPED_OUTSIDE_DIFF,
        evidence="Limit 2 is valid and rejected.",
    )
    for entry in (
        old,
        old.model_copy(update={"finding_id": "shadow", "disposition": Disposition.POSTED}),
        old.model_copy(update={"finding_id": "no-evidence", "evidence": ""}),
        old.model_copy(update={"finding_id": "refuted", "verdict": Verdict.REFUTED}),
        old.model_copy(
            update={"finding_id": "new", "bug": old.bug.model_copy(update={"changed_lines": "2"})}
        ),
    ):
        store.record_finding(REPO, 42, review, entry)
    return store, checkout, base, head


def test_nightly_uses_only_evidenced_backlog_and_dedupes_issues(
    backlog: tuple[Store, Repo, str, str],
) -> None:
    store, checkout, base, head = backlog
    assert predates_base(checkout, "settings.py", (1, 1), base, head)
    assert not predates_base(checkout, "settings.py", (1, 2), base, head)
    assert not predates_base(checkout, "settings.py", (1, 99), head, head)

    candidates = ledger_candidates(store, REPO, checkout)
    assert [c.entry.finding_id for c in candidates] == ["old"]
    github = FakeGitHub()
    out = run_nightly(store, github, candidates, max_issues=0, dry_run=True)
    assert out.deferred == [(REPO, "old")]
    out = run_nightly(store, github, candidates, max_issues=1, dry_run=True)
    assert len(out.would_file) == 1 and not github.issues

    out = run_nightly(store, github, candidates, max_issues=1)
    assert out.filed == [(REPO, "old", 1)]
    assert github.issues[0]["labels"] == [LABEL]
    assert candidates[0].entry.evidence in github.issues[0]["body"]

    out = run_nightly(store, github, candidates, max_issues=1)
    assert out.already_filed == [(REPO, "old")]
    assert len(github.issues) == 1


def test_nightly_batch_cli_consumes_only_matching_confirmed_results(
    backlog: tuple[Store, Repo, str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, checkout, base, _ = backlog
    api = MagicMock()
    api.__enter__.return_value = api
    api.files.create.return_value = SimpleNamespace(id="input-file")
    api.batches.create.return_value = SimpleNamespace(id="batch-1")
    api.batches.retrieve.return_value = SimpleNamespace(
        endpoint=nightly_batch.ENDPOINT,
        metadata={"purpose": nightly_batch.PURPOSE, "repo": REPO},
        status="in_progress",
        output_file_id=None,
    )
    monkeypatch.setattr("openai.OpenAI", lambda **_: api)
    args = [
        "experiments",
        "nightly",
        "--repo",
        REPO,
        "--checkout",
        str(checkout.path),
        "--store",
        store.path,
    ]
    assert main([*args, "--batch-submit", "review-model"]) == 0
    assert "batch_id=batch-1 submitted=1" in capsys.readouterr().out
    uploaded = api.files.create.call_args.kwargs["file"][1]
    request = json.loads(uploaded)
    assert request["body"]["model"] == "review-model"
    assert '<untrusted source="current source">' in request["body"]["messages"][1]["content"]

    collect_args = [*args, "--batch-id", "batch-1", "--dry-run"]
    assert main(collect_args) == 0
    assert "status=in_progress" in capsys.readouterr().out
    api.files.content.assert_not_called()

    api.batches.retrieve.return_value.status = "completed"
    api.batches.retrieve.return_value.output_file_id = "batch-output"
    message = {
        "content": json.dumps(
            {"verdict": "confirmed", "evidence": "settings.py:1 limits valid values."}
        )
    }
    response = {"status_code": 200, "body": {"choices": [{"message": message}]}}
    api.files.content.return_value.text = "\n".join(
        json.dumps({"custom_id": custom_id, "response": response})
        for custom_id in ("unrelated", request["custom_id"])
    )
    assert main([*collect_args, "--batch-ref", base]) == 0
    assert "confirmed=0" in capsys.readouterr().out  # context changed after the batch was prepared
    assert main(collect_args) == 0
    out = capsys.readouterr().out
    assert "confirmed=1" in out and "filed=0 would_file=1" in out

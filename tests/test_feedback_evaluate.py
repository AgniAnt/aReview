"""Rollout evidence: human shadow labels and the filter holdout (plan §6.2, §7)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from areview.cli import main
from areview.feedback import FeedbackConfig, evaluate
from areview.feedback.embed import HashingEmbedder
from areview.schema.bugs import Bug, BugCategory
from areview.schema.ledger import Disposition, LedgerEntry, Verdict, finding_id
from areview.store import Store

REPO = "acme/shop"
NOISE = "Variable name could be clearer in the helper"


def bug(summary: str, file: str = "a.py") -> Bug:
    return Bug(
        changed_file=file,
        changed_lines="1",
        bug_category=BugCategory.LOGIC_ERROR,
        summary=summary,
        comment=summary,
        diff_fix_suggestion="```diff\n```",
    )


def add(store: Store, pr: int, summary: str) -> int:
    entry = LedgerEntry(
        finding_id=finding_id("a.py", f"s{pr}", "logic-error"),
        head_sha="h",
        source="analyze",
        bug=bug(summary),
        verdict=Verdict.CONFIRMED,
        disposition=Disposition.POSTED,
    )
    return store.record_finding(REPO, pr, 1, entry)


def history(noise_later: int = 12, fixed_later: int = 12) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def row(summary: str, outcome: str) -> None:
        n = len(rows)
        rows.append(
            {
                "pr": n,
                "created": float(n),
                "outcome": outcome,
                "outcome_source": "human:test",
                "bug": bug(summary).model_dump(mode="json"),
            }
        )

    for i in range(10):
        row(NOISE, "wrong")
        row(f"Total ignores discount number {i} and charges full price", "fixed")
    for _ in range(noise_later):
        row(NOISE, "doesnt_matter")
    for i in range(fixed_later):
        row(f"Order {i} is saved twice when the retry fires", "fixed")
    return rows


def write(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_holdout_learns_only_from_before_the_cutoff(tmp_path: Path) -> None:
    rows = evaluate.from_jsonl(write(tmp_path / "h.jsonl", history()), REPO)
    report = evaluate.holdout(rows, HashingEmbedder(), FeedbackConfig(), split_at=20.0)
    assert (report["history"], report["holdout"], report["dropped"]) == (20, 24, 12)
    assert report["precision_without_filter"] == 0.5
    assert report["precision_with_filter"] == 1.0
    assert report["fixed_lost"] == 0 and report["precision_delta_ci95"][0] > 0
    assert report["verdict"].startswith("precision improved")
    # With the cutoff before any label, there is nothing to learn from.
    cold = evaluate.holdout(rows, HashingEmbedder(), FeedbackConfig(), split_at=0.0)
    assert cold["dropped"] == 0 and cold["verdict"].startswith("insufficient data")


def test_holdout_reports_too_little_data(tmp_path: Path) -> None:
    rows = evaluate.from_jsonl(write(tmp_path / "h.jsonl", history(3, 2)), REPO)
    report = evaluate.holdout(rows, HashingEmbedder(), FeedbackConfig(), split_at=20.0)
    assert report["verdict"] == "insufficient data: 5/20 labels in the holdout"


def test_human_only_ignores_machine_labels(tmp_path: Path) -> None:
    raw = history()
    for row in raw:
        row["outcome_source"] = "model"
    rows = evaluate.from_jsonl(write(tmp_path / "h.jsonl", raw), REPO)
    report = evaluate.holdout(rows, HashingEmbedder(), FeedbackConfig(), human_only=True)
    assert (report["history"], report["holdout"]) == (0, 0)
    assert report["verdict"].startswith("insufficient data")


def test_holdout_cli_reads_jsonl_and_store(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path / "h.jsonl", history())
    assert main(["feedback", "holdout", "--repo", REPO, "--history", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["holdout"] > 0
    db = tmp_path / "a.db"
    assert main(["feedback", "holdout", "--db", str(db), "--repo", REPO]) == 0
    assert json.loads(capsys.readouterr().out)["verdict"].startswith("insufficient data")


def test_shadow_labels_round_trip_and_only_people_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "a.db"
    store = Store(db)
    ids = [add(store, pr, f"finding {pr}") for pr in range(25)]
    store.update_finding(ids[0], outcome="fixed", outcome_source="model")
    common = ["--db", str(db), "--repo", REPO]
    assert main(["feedback", "shadow-sample", *common, "--count", "100"]) == 0
    sample = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert len(sample) == 24 and ids[0] not in {r["finding_row"] for r in sample}
    for i, row in enumerate(sample):
        row["outcome"] = None if i == 0 else "fixed"
    path = write(tmp_path / "s.jsonl", sample)

    assert main(["feedback", "shadow-report", *common, "--bar", "0.8"]) == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "insufficient data: 0/20 human labels"
    assert main(["feedback", "shadow-label", *common, "--file", str(path), "--labeler", "ana"]) == 0
    capsys.readouterr()
    assert main(["feedback", "shadow-report", *common, "--bar", "0.8"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert (report["human_labelled"], report["machine_labelled_ignored"]) == (23, 1)
    assert report["precision"] == 1.0 and report["meets_bar"]
    assert main(["feedback", "shadow-report", *common, "--bar", "0.95"]) == 1


def test_bad_label_file_writes_nothing(tmp_path: Path) -> None:
    store = Store(":memory:")
    add(store, 1, "one")
    [good] = evaluate.shadow_sample(store, REPO, 5)
    good["outcome"] = "fixed"
    path = write(tmp_path / "s.jsonl", [good, {**good, "finding_row": 999}])
    with pytest.raises(ValueError, match="no such finding"):
        evaluate.import_labels(store, REPO, path, "ana")
    with pytest.raises(ValueError, match="labeler"):
        evaluate.import_labels(store, REPO, path, "  ")
    assert store.findings_for(REPO)[0].outcome is None


@pytest.mark.parametrize(("successes", "total"), [(0, 0), (0, 10), (10, 10), (8, 10)])
def test_wilson_interval_stays_in_range(successes: int, total: int) -> None:
    interval = evaluate.wilson(successes, total)
    if total == 0:
        assert interval is None
    else:
        assert interval is not None
        assert 0 <= interval[0] <= successes / total <= interval[1] <= 1


def test_filter_is_opt_in() -> None:
    assert FeedbackConfig().filter_enabled is False

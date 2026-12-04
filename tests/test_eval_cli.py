from __future__ import annotations

import json
from pathlib import Path

import pytest

from areview.agent.review import ReviewOptions, ReviewRun, review
from areview.cli import main
from areview.evaluation import dataset as ds
from areview.evaluation.harness import evaluate, keep_change
from areview.evaluation.seeds import build_all
from areview.impact.git import Repo
from areview.schema.result import Incomplete, IncompleteReason


def det(rec: ds.DatasetRecord) -> ReviewRun:
    return review(Repo(Path(rec.repo)), rec.base_ref, rec.head_ref, ReviewOptions())


def test_deterministic_baseline_on_seeds(seed_records: dict[str, ds.DatasetRecord]) -> None:
    r = evaluate(list(seed_records.values()), det, runs=2, split=None)
    assert r["precision"] == 1.0
    assert r["recall"] == pytest.approx(0.75)  # misses the model-only seed by design
    assert r["per_category"]["unhandled-error-path"]["fn"] == 2
    assert r["stability"] == 1.0
    assert r["incomplete_runs"] == 0


def test_incomplete_runs_count_as_misses(seed_records: dict[str, ds.DatasetRecord]) -> None:
    def failing(rec: ds.DatasetRecord) -> ReviewRun:
        return ReviewRun(Incomplete(IncompleteReason.MODEL_ERROR))

    r = evaluate(list(seed_records.values()), failing, runs=1, split=None)
    assert r["recall"] == 0.0 and r["incomplete_runs"] == 6


def test_unaudited_records_are_excluded_by_default(
    seed_records: dict[str, ds.DatasetRecord],
) -> None:
    rec = seed_records["contract-added-param"]
    unaudited = ds.DatasetRecord(
        **{**rec.to_dict(), "known_bugs": rec.known_bugs, "audited": False}
    )  # type: ignore[arg-type]
    assert evaluate([unaudited], det, runs=1, split=None)["records"] == 0


def test_keep_change_rule() -> None:
    base = {
        "train": {"recall": 0.5, "precision": 0.8},
        "test": {"recall": 0.5, "precision": 0.8, "recall_ci95": (0.4, 0.6)},
    }
    better = {
        "train": {"recall": 0.7, "precision": 0.8},
        "test": {"recall": 0.7, "precision": 0.85},
    }
    assert keep_change(base, better)[0]
    overfit = {
        "train": {"recall": 0.9, "precision": 0.8},
        "test": {"recall": 0.5, "precision": 0.8},
    }
    assert not keep_change(base, overfit)[0]
    noise = {
        "train": {"recall": 0.55, "precision": 0.8},
        "test": {"recall": 0.58, "precision": 0.8},
    }
    ok, why = keep_change(base, noise)
    assert not ok and "noise" in why


def test_dataset_validation(tmp_path: Path) -> None:
    p = tmp_path / "d.jsonl"
    p.write_text(
        json.dumps(
            {
                "pr_id": "x",
                "repo": ".",
                "base_ref": "a",
                "head_ref": "b",
                "known_bugs": [],
                "split": "dev",
            }
        )
        + "\n"
    )
    with pytest.raises(ValueError, match="split"):
        ds.load(p)


def test_cli_review_and_eval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "seeds"
    build_all(root)
    rc = main(
        [
            "review",
            "--repo",
            str(root / "contract-added-param"),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--out",
            str(tmp_path / "run"),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["bugs"][0]["changed_file"] == "calculator.py"
    assert (tmp_path / "run" / "ledger.json").exists()

    rc = main(
        [
            "eval",
            "--dataset",
            str(root),
            "--runs",
            "1",
            "--split",
            "all",
            "--out",
            str(tmp_path / "ev"),
        ]
    )
    assert rc == 0
    report = json.loads((tmp_path / "ev" / "report.json").read_text())
    assert report["records"] == 6

    assert (
        main(
            [
                "review",
                "--repo",
                str(root / "contract-added-param"),
                "--base",
                "nope",
                "--head",
                "HEAD",
            ]
        )
        == 2
    )


def test_cli_agent_mode_needs_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AREVIEW_CHEAP_MODEL", raising=False)
    monkeypatch.delenv("AREVIEW_FRONTIER_MODEL", raising=False)
    root = tmp_path / "seeds"
    build_all(root)
    rc = main(
        [
            "review",
            "--mode",
            "agent",
            "--repo",
            str(root / "unhandled-env-parse"),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
        ]
    )
    assert rc == 2
    assert "AREVIEW_CHEAP_MODEL" in capsys.readouterr().err

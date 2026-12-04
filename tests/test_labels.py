from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from areview.cli import main
from areview.evaluation import dataset as ds
from areview.evaluation.labeler import agreement, build_brief, label_record, label_records
from areview.evaluation.labels import (
    Label,
    LabelStatus,
    LabelVerdict,
    apply_labels,
    load_labels,
    save_labels,
)
from areview.evaluation.szz import _is_fix, harvest_fixes
from areview.impact.git import Repo
from areview.llm.base import LLMError, StageConfig, ToolSpec
from tests.fakes import ScriptedLLM, tool


@pytest.fixture
def szz_repo(tmp_path: Path) -> Path:
    root = tmp_path / "app"
    root.mkdir()
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def commit(files: dict[str, str], msg: str) -> None:
        for rel, content in files.items():
            (root / rel).write_text(content)
        for args in (["add", "-A"], ["commit", "-q", "-m", msg]):
            subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)

    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, env=env, check=True)
    commit({"calc.py": "def total(items):\n    return sum(items)\n"}, "init")
    commit(
        {
            "calc.py": "def total(items):\n    return sum(items)\n\n\ndef avg(items):\n    return sum(items) / len(items)\n"
        },
        "feat: add avg",
    )
    commit(
        {
            "calc.py": "def total(items):\n    return sum(items)\n\n\ndef avg(items):\n    return sum(items) / len(items) if items else 0.0\n"
        },
        "fix(calc): avg of an empty list raised ZeroDivisionError (#7)",
    )
    commit({"README.md": "x\n"}, "docs: fix typo")
    return root


def test_is_fix() -> None:
    assert _is_fix("fix(calc): avoid crash")
    assert _is_fix("Fix crash on empty input")
    assert not _is_fix("feat(research): add a position-prior regression check")
    assert not _is_fix("docs: fix typo")
    assert not _is_fix("Fix typo in docs")


def test_szz_finds_introducing_commit(szz_repo: Path) -> None:
    records, stats = harvest_fixes(szz_repo)
    [rec] = records
    repo = Repo(szz_repo)
    assert repo.git("log", "-1", "--format=%s", rec.head_ref).strip() == "feat: add avg"
    assert rec.meta["szz_locations"] == [{"changed_file": "calc.py", "changed_lines": "6"}]
    assert rec.meta["refs"] == ["7"]
    assert rec.source == "fix" and not rec.audited
    assert stats.fix_commits == 1


def _label(pr: str, verdict: str = "bug", status: str = "proposed", **kw: Any) -> Label:
    bugs = kw.pop(
        "known_bugs",
        [{"changed_file": "calc.py", "changed_lines": "6", "bug_category": "unhandled-error-path"}]
        if verdict == "bug"
        else [],
    )
    return Label(
        pr_id=pr,
        verdict=verdict,
        known_bugs=bugs,
        rationale="r",
        confidence=0.8,
        labeler="t",
        status=status,
        **kw,
    )  # type: ignore[arg-type]


def test_apply_labels_only_confirmed_count(szz_repo: Path) -> None:
    [rec] = harvest_fixes(szz_repo)[0]
    labels = {rec.pr_id: _label(rec.pr_id)}
    assert apply_labels([rec], labels) == []
    [proposed] = apply_labels([rec], labels, include_proposed=True)
    assert not proposed.audited and proposed.known_bugs[0].changed_lines == "6"
    labels[rec.pr_id].status = LabelStatus.CONFIRMED
    [confirmed] = apply_labels([rec], labels)
    assert confirmed.audited and confirmed.source == "fix"
    labels[rec.pr_id] = _label(rec.pr_id, "not_bug", "confirmed")
    [clean] = apply_labels([rec], labels)
    assert clean.known_bugs == [] and clean.source == "clean"
    labels[rec.pr_id] = _label(
        rec.pr_id,
        "bug",
        "confirmed",
        known_bugs=[
            {"changed_file": "other.py", "changed_lines": "1", "bug_category": "logic-error"}
        ],
    )
    assert apply_labels([rec], labels) == []  # location outside the change is inconsistent


def test_label_record_with_model(szz_repo: Path) -> None:
    [rec] = harvest_fixes(szz_repo)[0]
    brief = build_brief(rec, Repo(szz_repo), fetch_issues=False)
    assert "ZeroDivisionError" in brief and '"changed_lines": "6"' in brief

    def script(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        text = tool(tools, "read_file").handler(
            {"ref": "commit", "path": "calc.py", "start_line": None, "end_line": None}
        )  # type: ignore[misc]
        assert "len(items)" in text
        assert "error" in tool(tools, "read_file").handler(
            {"ref": "nope", "path": "calc.py", "start_line": None, "end_line": None}
        )  # type: ignore[misc]
        return {
            "verdict": "bug",
            "known_bugs": [
                {
                    "changed_file": "calc.py",
                    "changed_lines": "6",
                    "bug_category": "unhandled-error-path",
                }
            ],
            "rationale": "avg divides by len(items) with no empty check",
            "evidence": ["calc.py:6", "fix #7"],
            "confidence": 0.9,
        }

    label = label_record(rec, ScriptedLLM({"label": script}), "fake-model", fetch_issues=False)
    assert label.verdict is LabelVerdict.BUG and label.status is LabelStatus.PROPOSED
    assert label.known_bugs[0].bug_category.value == "unhandled-error-path"


def test_inconsistent_model_label_becomes_unsure(szz_repo: Path) -> None:
    [rec] = harvest_fixes(szz_repo)[0]
    bad = {"verdict": "bug", "known_bugs": [], "rationale": "x", "evidence": [], "confidence": 0.9}
    label = label_record(rec, ScriptedLLM({"label": bad}), "fake", fetch_issues=False)
    assert label.verdict is LabelVerdict.UNSURE and "inconsistent" in label.rationale


def test_label_records_resumes_and_counts_failures(szz_repo: Path, tmp_path: Path) -> None:
    [rec] = harvest_fixes(szz_repo)[0]
    out = tmp_path / "labels.jsonl"
    ok = {
        "verdict": "not_bug",
        "known_bugs": [],
        "rationale": "x",
        "evidence": [],
        "confidence": 0.5,
    }
    stats, _ = label_records(
        [rec], lambda: ScriptedLLM({"label": ok}), out, "fake", fetch_issues=False
    )
    assert stats.labelled == 1
    stats, _ = label_records(
        [rec], lambda: ScriptedLLM({"label": ok}), out, "fake", fetch_issues=False
    )
    assert stats.skipped == 1 and stats.labelled == 0
    out.unlink()
    stats, _ = label_records(
        [rec], lambda: ScriptedLLM({"label": LLMError("down")}), out, "fake", fetch_issues=False
    )
    assert stats.failed == 1 and not out.read_text().strip()


def test_agreement() -> None:
    a = {"x": _label("x"), "y": _label("y", "not_bug"), "z": _label("z")}
    b = {
        "x": _label("x"),
        "y": _label("y"),
        "z": _label(
            "z",
            known_bugs=[
                {"changed_file": "calc.py", "changed_lines": "40", "bug_category": "logic-error"}
            ],
        ),
    }
    r = agreement(a, b)
    assert r["shared"] == 3
    assert r["verdict_agreement"] == pytest.approx(2 / 3)
    assert r["location_agreement"] == pytest.approx(0.5)


def test_cli_confirm_and_apply(
    szz_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec_path = tmp_path / "recs.jsonl"
    assert (
        main(["dataset", "harvest-fixes", "--repo", str(szz_repo), "--out", str(tmp_path / "h")])
        == 0
    )
    [rec] = ds.load(tmp_path / "h")
    rec_path.write_text(json.dumps(rec.to_dict()) + "\n")
    labels_path = tmp_path / "labels.jsonl"
    save_labels(labels_path, [_label(rec.pr_id)])
    answers = iter(["x", "a"])  # invalid input is re-asked
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    assert (
        main(
            [
                "dataset",
                "confirm",
                "--labels",
                str(labels_path),
                "--records",
                str(rec_path),
                "--reviewer",
                "nr",
            ]
        )
        == 0
    )
    [lb] = load_labels(labels_path).values()
    assert lb.status is LabelStatus.CONFIRMED and lb.confirmed_by == "nr"
    out = tmp_path / "labelled.jsonl"
    assert (
        main(
            [
                "dataset",
                "apply-labels",
                "--records",
                str(rec_path),
                "--labels",
                str(labels_path),
                "--out",
                str(out),
            ]
        )
        == 0
    )
    [final] = ds.load(out)
    assert final.audited and final.known_bugs[0].bug_category == "unhandled-error-path"

"""Historical replay: control sampling, the miss oracle, and the summary."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from areview.cli import main
from areview.evaluation.dataset import DatasetRecord
from areview.risk import RiskConfig, history
from tests.test_harvest import commit


def _repo(tmp_path: Path) -> tuple[Path, list[DatasetRecord]]:
    root = tmp_path / "shop"
    root.mkdir()
    env = {
        "HOME": str(tmp_path),  # isolate from the developer's global git config
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }

    def git(*a: str) -> str:
        return subprocess.run(
            ["git", *a], cwd=root, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-q", "-b", "main")
    base = commit(root, git, {"app/auth/login.py": "def ok():\n    return True\n"}, "base")
    reverted = commit(root, git, {"app/auth/login.py": "def ok():\n    return False\n"}, "tighten")
    for n in range(4):
        commit(root, git, {"util.py": f"X = {n}\n"}, f"ordinary {n}")
    commit(root, git, {"app/auth/login.py": "def ok():\n    return True\n"}, 'Revert "tighten"')
    commit(root, git, {"notes.py": "def name():\n    return 't'\n"}, "late")
    second = commit(root, git, {"lib/signing_keys.py": "K = 1\n"}, "keys")
    records = [
        DatasetRecord(
            pr_id=f"shop/revert/{head[:8]}",
            repo=str(root),
            base_ref=parent,
            head_ref=head,
            known_bugs=[],
            source="revert",
        )
        for parent, head in [(base, reverted), (f"{second}~1", second)]
    ]
    return root, records


def test_replay_scores_both_groups_and_reports_coverage(tmp_path: Path) -> None:
    root, records = _repo(tmp_path)
    rows, summary = history.replay(records, [root], RiskConfig())
    assert [r.group for r in rows] == ["reverted", "reverted", "control", "control"]
    assert not summary["errors"]
    assert summary["groups"]["reverted"]["areas"]["auth"] == 1
    assert summary["hard_block_misses"] == []
    assert summary["uncovered_sensitive_paths"]["paths"] == ["shop:lib/signing_keys.py"]
    assert not summary["separation"]["enough_data"]
    controls = {r.head for r in rows if r.group == "control"}
    assert not controls & {r.head_ref for r in records}
    # The sample is fixed by commit hashes.
    again, _ = history.replay(records, [root], RiskConfig())
    assert {r.head for r in again if r.group == "control"} == controls
    assert "too few commits" in history.markdown(summary)


def test_a_path_the_gate_loses_is_reported_as_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, records = _repo(tmp_path)
    from areview.risk import bands

    monkeypatch.setattr(bands, "detect", lambda *a, **k: [])
    _, summary = history.replay(records, [root], RiskConfig(), controls_per_revert=0)
    assert [m.split(" ", 2)[2] for m in summary["hard_block_misses"]] == ["auth: app/auth/login.py"]


def test_history_cli_writes_reports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, records = _repo(tmp_path)
    dataset = tmp_path / "records.jsonl"
    dataset.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records))
    out = tmp_path / "out"
    args = ["risk", "history", "--records", str(dataset), "--repo", str(root), "--jobs", "1"]
    assert main([*args, "--out", str(out)]) == 0
    assert json.loads((out / "summary.json").read_text())["commits"] == 4
    assert (out / "history.md").read_text().startswith("# Historical risk replay")
    assert len((out / "commits.jsonl").read_text().splitlines()) == 4


def test_auc_counts_ties_as_half() -> None:
    assert history.auc([2.0], [1.0]) == 1.0
    assert history.auc([1.0], [1.0]) == 0.5
    assert history.auc([], [1.0]) is None

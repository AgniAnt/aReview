from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

from areview.evaluation.harvest import REVERT_SUBJECT, harvest_reverts

Git = Callable[..., str]


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Git]:
    root = tmp_path / "proj"
    root.mkdir()
    env = {
        "HOME": str(tmp_path),  # isolate from the developer's global git config (signing etc.)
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
    (root / "lib.py").write_text("def f(a):\n    return a\n\n\ndef g():\n    return 1\n")
    git("add", "-A")
    git("commit", "-q", "-m", "init")
    return root, git


def commit(root: Path, git: Git, files: dict[str, str], msg: str) -> str:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    git("add", "-A")
    git("commit", "-q", "-m", msg)
    return git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    "subject",
    [
        'Revert "Add thing"',
        'Revert "Add thing (#12)" (#34)',
        'Reverted "Fixed #123 -- Made X do Y."',
        'Revert "Add thing".',
        'Refs #37348 -- Reverted "Refs #36806 -- Removed null=True.".',
        'Fixed #36843, #36793 -- Reverted "Fixed #27489 -- Renamed permissions."',
        '⏪️ Revert "✨ Add support for X" (#12128)',
    ],
)
def test_subject_formats(subject: str) -> None:
    assert REVERT_SUBJECT.match(subject)


def test_git_revert_style(repo: tuple[Path, Git]) -> None:
    root, git = repo
    bad = commit(
        root,
        git,
        {"lib.py": "def f(a, b):\n    return a\n\n\ndef g():\n    return 1\n"},
        "Change f",
    )
    git("revert", "--no-edit", bad)
    records, stats = harvest_reverts(root)
    [rec] = records
    assert rec.head_ref == bad and rec.source == "revert" and not rec.audited
    assert rec.base_ref == git("rev-parse", f"{bad}^")
    [loc] = rec.meta["candidate_locations"]
    assert loc == {"changed_file": "lib.py", "changed_lines": "1", "symbol": "lib.f"}
    assert stats.kept == 1


def test_squash_merge_style_without_sha(repo: tuple[Path, Git]) -> None:
    root, git = repo
    bad = commit(
        root,
        git,
        {"lib.py": "def f(a):\n    return a + 1\n\n\ndef g():\n    return 1\n"},
        "Tweak f (#12)",
    )
    commit(
        root,
        git,
        {"lib.py": "def f(a):\n    return a\n\n\ndef g():\n    return 1\n"},
        'Revert "Tweak f (#12)" (#13)\n\nThis broke callers that pass None; regression in 2.1.',
    )
    [rec] = harvest_reverts(root)[0]
    assert rec.head_ref == bad
    assert rec.meta["bug_signal"] > 0
    assert "regression" in rec.meta["bug_words"]
    assert "12" in rec.meta["refs"] or "13" in rec.meta["refs"]


def test_skips_revert_of_revert_tests_only_and_large(repo: tuple[Path, Git]) -> None:
    root, git = repo
    t = commit(root, git, {"tests/test_lib.py": "def test_x():\n    assert True\n"}, "Add test")
    git("revert", "--no-edit", t)
    reverted_revert = git("rev-parse", "HEAD")
    # Older git names this 'Revert "Revert ..."' (newer git says "Reapply"); write it explicitly.
    git("revert", "--no-commit", reverted_revert)
    git("commit", "-q", "-m", 'Revert "Revert "Add test""')
    big = commit(root, git, {"big.py": "".join(f"x{i} = {i}\n" for i in range(50))}, "Big")
    git("revert", "--no-edit", big)
    records, stats = harvest_reverts(root, max_lines=20)
    assert records == []
    assert stats.no_python == 1
    assert stats.revert_of_revert == 1
    assert stats.too_large == 1

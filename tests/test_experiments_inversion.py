from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from areview.experiments import inversion
from areview.impact.git import Repo


@pytest.mark.parametrize(
    ("trailer", "family"),
    [
        ("Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>", "anthropic"),
        ("co-authored-by: Codex <codex@openai.com>", "openai"),
        ("Co-authored-by: ChatGPT <noreply@openai.com>", "openai"),
        ("Co-authored-by: GPT-5 agent <bot@example.com>", "openai"),
        ("Co-authored-by: Gemini <gemini@google.com>", "google"),
        ("Co-authored-by: Copilot <198982749+Copilot@users.noreply.github.com>", "copilot"),
        ("Co-authored-by: Cursor Agent <cursoragent@cursor.com>", "cursor"),
    ],
)
def test_trailer_families(trailer: str, family: str) -> None:
    msg = f"fix: thing\n\nBody text.\n\n{trailer}\n"
    [sig] = inversion.trailer_signals(msg)
    assert sig.family == family and sig.source == "trailer"


def test_human_trailers_and_mentions_are_ignored() -> None:
    msg = "docs: mention Claude in prose\n\nCo-authored-by: Jane Egypt <jane@example.com>\n"
    assert inversion.trailer_signals(msg) == []
    assert (
        inversion.trailer_signals(
            "docs: add a trailer example\n\nCo-authored-by: Codex <bot@openai.com>\n\nMore details."
        )
        == []
    )


@pytest.mark.parametrize(
    ("branch", "family"),
    [
        ("codex/fix-login", "openai"),
        ("refs/heads/claude/refactor", "anthropic"),
        ("someone:cursor/abc", "cursor"),
        ("copilot/fix-123", "copilot"),
        ("devin/1700000-task", "devin"),
        ("feature/codex-support", None),
        (None, None),
    ],
)
def test_branch_prefixes(branch: str | None, family: str | None) -> None:
    sig = inversion.branch_signal(branch)
    assert (sig.family if sig else None) == family


def test_configurable_prefix_and_detect_dedupes() -> None:
    sig = inversion.branch_signal("jules/x", {"jules/": "google"})
    assert sig is not None and sig.family == "google"
    signals = inversion.detect(
        ["a\n\nCo-Authored-By: Claude <noreply@anthropic.com>", "b\n\nCo-Authored-By: Claude Code"],
        branch="claude/x",
    )
    assert [(s.family, s.source) for s in signals] == [("anthropic", "trailer")]


def test_pick_reviewer_family() -> None:
    configured = ["anthropic", "openai", "google"]
    assert inversion.pick_reviewer_family({"anthropic"}, configured) == "openai"
    assert inversion.pick_reviewer_family({"OpenAI", "anthropic"}, configured) == "google"
    assert inversion.pick_reviewer_family(set(), configured) == "anthropic"
    assert inversion.pick_reviewer_family({"anthropic"}, ["anthropic"]) is None


def git_env(home: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    env = git_env(repo)
    for rel, text in files.items():
        (repo / rel).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, env=env, check=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, env=git_env(path), check=True)
    return path


def test_commit_messages_from_repo(tmp_path: Path) -> None:
    root = init_repo(tmp_path / "r")
    base = commit(root, {"a.py": "x = 1\n"}, "base")
    commit(root, {"a.py": "x = 2\n"}, "one\n\nCo-Authored-By: Gemini <g@google.com>")
    head = commit(root, {"a.py": "x = 3\n"}, "two\n\nCo-Authored-By: Codex <c@openai.com>")
    repo = Repo(root)
    assert len(inversion.commit_messages(repo, head)) == 1
    msgs = inversion.commit_messages(repo, head, base)
    assert len(msgs) == 2
    assert {s.family for s in inversion.detect(msgs)} == {"google", "openai"}

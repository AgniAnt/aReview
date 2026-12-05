"""New lockfile names become held `security` candidates, never findings on their own."""

from __future__ import annotations

import json
from typing import Any

import pytest

from areview.agent.dependencies import UnreadableLockfile, locked_names
from areview.agent.review import ReviewOptions, review
from areview.llm.base import StageConfig, ToolSpec
from areview.schema.ledger import Disposition
from areview.schema.result import Complete
from tests.conftest import MakeRepo
from tests.fakes import ScriptedLLM

UV = 'version = 1\n\n[[package]]\nname = "httpx"\nversion = "1.0"\n'
UV_HEAD = UV + '\n[[package]]\nname = "Left_Pad"\nversion = "0.1"\n'


@pytest.mark.parametrize(
    ("path", "text", "names"),
    [
        ("uv.lock", UV_HEAD, {"httpx", "left-pad"}),
        ("poetry.lock", UV, {"httpx"}),
        (
            "package-lock.json",
            json.dumps(
                {"packages": {"": {}, "node_modules/a": {}, "node_modules/a/node_modules/@s/b": {}}}
            ),
            {"a", "@s/b"},
        ),
        (
            "npm-shrinkwrap.json",
            json.dumps({"dependencies": {"a": {"dependencies": {"b": {}}}}}),
            {"a", "b"},
        ),
        (
            "requirements-dev.txt",
            "# tools\nRuff>=0.6\n-r base.txt\nmypy[faster]==1.0 ; python_version > '3'\n",
            {"ruff", "mypy"},
        ),
    ],
)
def test_locked_names(path: str, text: str, names: set[str]) -> None:
    assert locked_names(path, text) == names


def test_malformed_lockfile_is_an_error_not_an_empty_set() -> None:
    with pytest.raises(UnreadableLockfile):
        locked_names("uv.lock", "[[package]\n")


@pytest.mark.parametrize("mode", ["deterministic", "agent"])
def test_new_name_is_held_and_shown_to_the_analyst(make_repo: MakeRepo, mode: str) -> None:
    repo, base, head = make_repo({"uv.lock": UV, "a.py": "X = 1\n"}, {"uv.lock": UV_HEAD})
    briefs: list[str] = []

    def analyze(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        briefs.append(user)
        return {"candidates": []}

    llm = ScriptedLLM({"find_context": {"selections": []}, "analyze": analyze})
    run = review(repo, base, head, ReviewOptions(mode=mode), llm if mode == "agent" else None)
    assert isinstance(run.result, Complete) and run.result.report.bugs == []
    [entry] = [e for e in run.ledger if e.source == "dependencies"]
    assert (entry.symbol, entry.disposition) == ("left-pad", Disposition.HELD)
    assert entry.bug.changed_file == "uv.lock" and entry.bug.changed_lines == "8"
    if mode == "agent":
        assert '<untrusted source="new_dependencies">\nuv.lock:8 left-pad' in briefs[0]

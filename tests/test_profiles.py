from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from areview.agent import profiles
from areview.agent.review import ReviewOptions, ReviewRun, review
from areview.cli import main
from areview.experiments.variants import Variant, load, options_for
from areview.github.cli import load_config
from areview.llm.base import LLMRefusal, StageConfig, ToolSpec
from areview.runner import RunRequest
from areview.sandbox.runner import review_argv
from areview.schema.ledger import Disposition
from areview.schema.result import Complete, Incomplete, IncompleteReason
from tests.conftest import MakeRepo
from tests.fakes import ScriptedLLM

BASE = {
    "app/orders.py": (
        "def cancel(user, order):\n"
        "    if order.owner != user:\n"
        "        raise PermissionError\n"
        "    order.state = 'cancelled'\n"
    )
}
HEAD = {"app/orders.py": "def cancel(user, order):\n    order.state = 'cancelled'\n"}


def candidate(category: str, lines: str = "2") -> dict[str, Any]:
    return {
        "changed_file": "app/orders.py",
        "changed_lines": lines,
        "bug_category": category,
        "summary": "The ownership check was removed.",
        "comment": "app/orders.py:2 now cancels any order for any user.",
        "diff_fix_suggestion": "```diff\n+    if order.owner != user:\n```",
        "symbol": "app.orders.cancel",
        "evidence": "app/orders.py:2",
    }


def script(**stages: Any) -> ScriptedLLM:
    return ScriptedLLM(
        {
            "find_context": {"selections": []},
            "analyze": {"candidates": []},
            "verify": {"verdict": "confirmed", "is_nit": False, "reason": "r", "evidence": "e"},
            **stages,
        }
    )


def run(make_repo: MakeRepo, llm: ScriptedLLM, *names: str) -> ReviewRun:
    repo, base, head = make_repo(BASE, HEAD)
    return review(repo, base, head, ReviewOptions(mode="agent", profiles=names), llm)


def test_profiles_are_off_by_default(make_repo: MakeRepo) -> None:
    llm = script()
    assert isinstance(run(make_repo, llm).result, Complete)
    assert llm.calls == ["find_context", "analyze"]


def test_profile_candidate_goes_through_the_verifier(make_repo: MakeRepo) -> None:
    seen: dict[str, Any] = {}

    def access(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        seen["tools"] = sorted(t.name for t in tools)
        return {"candidates": [candidate("security")]}

    llm = script(profile_access_control=access)
    got = run(make_repo, llm, "access-control")
    assert llm.calls == ["find_context", "analyze", "profile_access_control", "verify"]
    assert isinstance(got.result, Complete)
    assert [b.bug_category.value for b in got.result.report.bugs] == ["security"]
    [entry] = got.ledger
    assert (entry.source, entry.disposition) == ("profile:access-control", Disposition.POSTED)
    # Only the read-only repository tools: nothing runs code or reaches a network.
    assert seen["tools"] == ["check_binding", "find_callers", "grep", "list_files", "read_file"]


def test_profile_schema_and_ledger_hold_it_to_its_categories(make_repo: MakeRepo) -> None:
    enums: list[list[str]] = []

    def access(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        return {"candidates": [candidate("logic-error")]}

    class Spy(ScriptedLLM):
        def run_tool_loop(self, stage, system, user, tools, terminal):  # type: ignore[no-untyped-def]
            if stage.name == "profile_access_control":
                item = terminal.parameters["properties"]["candidates"]["items"]
                enums.append(item["properties"]["bug_category"]["enum"])
            return super().run_tool_loop(stage, system, user, tools, terminal)

    llm = Spy({**script().script, "profile_access_control": access})
    got = run(make_repo, llm, "access-control")
    assert enums == [["security"]]
    assert "verify" not in llm.calls
    assert isinstance(got.result, Complete) and got.result.report.bugs == []
    assert [e.disposition for e in got.ledger] == [Disposition.DROPPED_INVALID]


def test_refuted_profile_candidate_is_not_posted(make_repo: MakeRepo) -> None:
    llm = script(
        profile_access_control={"candidates": [candidate("security")]},
        verify={"verdict": "refuted", "is_nit": False, "reason": "r", "evidence": ""},
    )
    got = run(make_repo, llm, "access-control")
    assert isinstance(got.result, Complete) and got.result.report.bugs == []


def test_profile_refusal_makes_the_review_incomplete(make_repo: MakeRepo) -> None:
    llm = script(profile_access_control=LLMRefusal("no"))
    got = run(make_repo, llm, "access-control")
    assert isinstance(got.result, Incomplete)
    assert got.result.reason is IncompleteReason.REFUSAL


def test_unknown_or_deterministic_profiles_are_rejected(
    make_repo: MakeRepo, tmp_path: Path
) -> None:
    repo, base, head = make_repo(BASE, HEAD)
    with pytest.raises(ValueError, match="unknown review profile"):
        review(repo, base, head, ReviewOptions(mode="agent", profiles=("nope",)), script())
    with pytest.raises(ValueError, match="agent mode"):
        review(repo, base, head, ReviewOptions(profiles=("access-control",)))
    argv = ["review", "--repo", str(repo.path), "--base", base, "--head", head]
    assert main([*argv, "--profile", "access-control"]) == 2

    config = tmp_path / "areview.toml"
    config.write_text('[github]\nmode = "deterministic"\nprofiles = ["access-control"]\n')
    with pytest.raises(ValueError, match="agent"):
        load_config(str(config))
    config.write_text('[github]\nmode = "agent"\nprofiles = ["access-control"]\n')
    assert load_config(str(config)).profiles == ["access-control"]


def test_variant_and_sandbox_carry_profiles(tmp_path: Path) -> None:
    variant = Variant.from_dict({"name": "v", "mode": "agent", "profiles": ["data-integrity"]})
    assert options_for(variant).profiles == ("data-integrity",)
    with pytest.raises(ValueError, match="agent mode"):
        Variant.from_dict({"name": "v", "profiles": ["data-integrity"]})
    req = RunRequest(tmp_path, "b", "h", mode="agent")
    assert "--profile" not in review_argv(req, "/work", "/out", "/in", False, False, None)
    argv = review_argv(
        replace(req, profiles=("data-integrity",)), "/work", "/out", "/in", False, False, None
    )
    assert argv[argv.index("--profile") + 1] == "data-integrity"


def test_profile_prompts_stay_defensive() -> None:
    for profile in profiles.PROFILES.values():
        prompt = profiles.system_prompt(profile)
        assert "Do not write exploit code, attack payloads" in prompt
        assert "<untrusted>" in prompt


def test_shipped_profile_variant_loads() -> None:
    path = Path(__file__).resolve().parents[1] / "eval" / "variants" / "agent-profiles.toml"
    assert set(load(path).profiles) == set(profiles.PROFILES)

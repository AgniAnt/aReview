from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from areview.cli import main
from areview.evaluation.dataset import DatasetRecord
from areview.experiments import variants
from areview.experiments.variants import StageControlLLM, Variant
from areview.impact.git import Repo
from areview.llm.base import StageConfig, Tier, ToolSpec
from areview.schema.result import Complete
from areview.store import Store
from areview.wiki.crawl import Crawler
from areview.wiki.store import WikiStore
from tests.fakes import ScriptedLLM

TERMINAL = ToolSpec("t", "t", {"type": "object"})

PORT_BUG = {
    "changed_file": "config.py",
    "changed_lines": "5",
    "bug_category": "unhandled-error-path",
    "summary": "port() raises when PORT is unset or not numeric.",
    "comment": "config.py:5 reads os.environ['PORT'] without a default; KeyError when unset.",
    "diff_fix_suggestion": "```diff\n-    return int(os.environ['PORT'])\n+    return int(os.environ.get('PORT', '8080'))\n```",
    "symbol": "config.port",
    "evidence": "config.py:5; run with PORT unset -> KeyError",
}


def test_load_toml(tmp_path: Path) -> None:
    p = tmp_path / "agent-high.toml"
    p.write_text(
        'mode = "agent"\nfamily = "openai"\nverifiers = 3\nwiki = true\n'
        '[models]\ncheap = "small"\nfrontier = "big"\nverify = "other"\n'
        '[effort]\nfind_context = "low"\nanalyze = "max"\nverify = "high"\n'
    )
    v = variants.load(p)
    assert v.name == "agent-high" and v.mode == "agent" and v.family == "openai"
    assert (v.cheap_model, v.frontier_model, v.verify_model) == ("small", "big", "other")
    assert v.effort == {"find_context": "low", "analyze": "max", "verify": "high"}
    assert v.verifiers == 3 and v.threshold == 2 and v.wiki
    assert (
        v.fingerprint()
        != v.__class__(name="x", cheap_model="small", frontier_model="bigger").fingerprint()
    )
    assert (
        v.fingerprint()
        == Variant(
            name="other", cheap_model="small", frontier_model="big", verify_model="other"
        ).fingerprint()
    )
    assert (
        v.fingerprint()
        != Variant(name="other", cheap_model="small", frontier_model="big").fingerprint()
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "x", "mode": "magic"},
        {"name": "x", "effort": {"analyze": "huge"}},
        {"name": "x", "effort": {"plan": "low"}},
        {"name": "x", "verifiers": 0},
        {"name": "x", "verifiers": 2, "vote_threshold": 3},
        {"name": "x", "colour": "red"},
        {"name": "x", "models": {"tiny": "m"}},
    ],
)
def test_invalid_variants_rejected(bad: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Variant.from_dict(bad)


def test_stage_control_sets_effort_per_stage() -> None:
    seen: dict[str, str | None] = {}

    def record(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        seen[stage.name] = stage.effort
        return {}

    inner = ScriptedLLM({"find_context": record, "analyze": record, "verify": record})
    llm = StageControlLLM(inner, {"find_context": "medium", "verify": "max"})
    for name in ("find_context", "analyze", "verify"):
        llm.run_tool_loop(StageConfig(name, Tier.FRONTIER, "high"), "s", "u", [], TERMINAL)
    assert seen == {"find_context": "medium", "analyze": "high", "verify": "max"}


def _panel(votes: list[str]) -> ScriptedLLM:
    it = iter(votes)
    return ScriptedLLM(
        {
            "verify": lambda s, u, t: {
                "verdict": next(it),
                "is_nit": False,
                "reason": "r",
                "evidence": "e",
            }
        }
    )


def test_verifier_panel_votes() -> None:
    stage = StageConfig("verify", Tier.FRONTIER, "high")
    inner = _panel(["confirmed", "refuted", "confirmed"])
    out = StageControlLLM(inner, {}, verifiers=3, threshold=2).run_tool_loop(
        stage, "s", "u", [], TERMINAL
    )
    assert out["verdict"] == "confirmed" and out["reason"].startswith("2/3 verifiers confirmed")
    assert inner.calls == ["verify"] * 3

    out = StageControlLLM(_panel(["confirmed", "refuted", "uncertain"]), {}, 3, 2).run_tool_loop(
        stage, "s", "u", [], TERMINAL
    )
    assert out["verdict"] == "refuted"
    out = StageControlLLM(_panel(["confirmed", "uncertain"]), {}, 2, 2).run_tool_loop(
        stage, "s", "u", [], TERMINAL
    )
    assert out["verdict"] == "uncertain"


def test_run_variant_agent_and_deterministic(seed_records: dict[str, DatasetRecord]) -> None:
    rec = seed_records["unhandled-env-parse"]
    det = variants.run_variant(Variant(name="det"), rec, None)
    assert isinstance(det.result, Complete) and det.result.report.bugs == []

    made: list[str] = []

    def factory(v: Variant) -> ScriptedLLM:
        made.append(v.name)
        return ScriptedLLM(
            {
                "find_context": {"selections": []},
                "analyze": {"candidates": [PORT_BUG]},
                "verify": {"verdict": "confirmed", "is_nit": False, "reason": "r", "evidence": "e"},
            }
        )

    tool_calls: list[bool] = []

    def ctx(v: Variant, r: DatasetRecord) -> list[ToolSpec]:
        tool_calls.append(v.wiki)
        return []

    agent = Variant(name="agent", mode="agent", wiki=True)
    run = variants.run_variant(agent, rec, factory, ctx)
    assert isinstance(run.result, Complete) and len(run.result.report.bugs) == 1
    assert made == ["agent"] and tool_calls == [True]
    with pytest.raises(ValueError):
        variants.run_variant(agent, rec, None)


def test_compare_cli_loads_wiki_for_only_enabled_variant(
    seed_records: dict[str, DatasetRecord], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = seed_records["unhandled-env-parse"]
    dataset = tmp_path / "dataset.jsonl"
    data = record.to_dict()
    data["meta"] = {"wiki_key": "historical-config"}
    dataset.write_text(json.dumps(data) + "\n")
    db_path = tmp_path / "wiki.db"
    Crawler(WikiStore(Store(db_path))).crawl(
        Repo(Path(record.repo)), "historical-config", record.base_ref
    )

    seen = []

    def make_llm(variant: Variant) -> ScriptedLLM:
        def check_context(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
            wiki = next((t for t in tools if t.name == "wiki_lookup"), None)
            seen.append(variant.name)
            if variant.wiki:
                assert wiki is not None and wiki.handler is not None
                result = wiki.handler({"path": "config.py", "symbol": "port"})
                assert record.base_ref in result
            else:
                assert wiki is None
            return {"selections": []}

        return ScriptedLLM({"find_context": check_context, "analyze": {"candidates": []}})

    monkeypatch.setattr(variants, "live_llm_factory", make_llm)
    args = ["experiments", "compare", "--dataset", str(dataset), "--runs", "1"]
    for name in ("off", "on"):
        variant_path = tmp_path / f"{name}.toml"
        variant_path.write_text(f'mode = "agent"\nwiki = {str(name == "on").lower()}\n')
        args.extend(["--variant", str(variant_path)])

    assert main(args) == 2
    assert main([*args, "--wiki-db", str(db_path)]) == 0
    assert seen == ["off", "on"]

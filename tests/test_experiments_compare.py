from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.seeds import SEEDS, build_seed
from areview.experiments import compare as cmp
from areview.experiments import variants
from areview.experiments.variants import Variant
from areview.llm.base import StageConfig, ToolSpec
from tests.fakes import ScriptedLLM
from tests.test_experiments_variants import PORT_BUG

SEED = {s.name: s for s in SEEDS}


class PricedLLM(ScriptedLLM):
    def __init__(self, script: Any, usd: float) -> None:
        super().__init__(script)
        self.usd = usd

    def usage_summary(self) -> dict[str, Any]:
        return {**super().usage_summary(), "usd": self.usd}


def _analyze(finds: bool) -> Any:
    def run(stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        hit = finds and '<untrusted source="changed_files">\nconfig.py\n' in user
        return {"candidates": [PORT_BUG] if hit else []}

    return run


def factory(finds: bool, usd: float = 0.01) -> variants.LLMFactory:
    def make(v: Variant) -> PricedLLM:
        return PricedLLM(
            {
                "find_context": {"selections": []},
                "analyze": _analyze(finds),
                "verify": {"verdict": "confirmed", "is_nit": False, "reason": "r", "evidence": "e"},
            },
            usd,
        )

    return make


@pytest.fixture(scope="module")
def mixed_records(tmp_path_factory: pytest.TempPathFactory) -> list[DatasetRecord]:
    """Per split: one bug the binding checker finds and three model-only bugs, so the
    baseline's recall CI stays below 1.0 and a full-recall variant is beyond noise."""
    root = tmp_path_factory.mktemp("mixed")
    recs = []
    for split in ("train", "test"):
        recs.append(
            build_seed(replace(SEED["contract-added-param"], name=f"c-{split}", split=split), root)
        )
        for i in range(3):
            seed = replace(SEED["unhandled-env-parse"], name=f"env{i}-{split}", split=split)
            recs.append(build_seed(seed, root))
    return recs


def _reviewers(table: dict[str, variants.LLMFactory | None]) -> Any:
    return lambda v: variants.reviewer_for(v, table[v.name])


def test_agent_variant_beats_deterministic_baseline(
    mixed_records: list[DatasetRecord], tmp_path: Path
) -> None:
    a = Variant(name="det")
    b = Variant(name="agent", mode="agent", family="openai")
    result = cmp.compare(
        mixed_records,
        [a, b],
        _reviewers({"det": None, "agent": factory(True)}),
        runs=2,
        out_dir=tmp_path,
    )
    det, agent = result["summary"]["det"], result["summary"]["agent"]
    assert det["test"]["recall"] == pytest.approx(0.25) and agent["test"]["recall"] == 1.0
    assert det["train"]["recall"] == pytest.approx(0.25) and agent["train"]["recall"] == 1.0
    assert agent["test"]["precision"] == 1.0 and agent["test"]["stability"] == 1.0
    assert agent["test"]["mean_usd_per_review"] == pytest.approx(0.01)
    assert det["test"]["recall_ci95"] is not None and det["test"]["recall_ci95"][1] < 1.0
    assert agent["test"]["incomplete_runs"] == 0
    v = result["verdicts"]["agent"]
    assert v["keep"], v["keep_reason"]
    # The agent costs money and the deterministic baseline does not: not equal cost (D12).
    assert v["equal_cost"]["winner"] == "candidate" and v["equal_cost"]["adopt"] == "baseline"
    for name in ("det", "agent"):
        assert (tmp_path / name / "report.json").exists()
        assert (tmp_path / name / "test" / "runs").is_dir()
    assert (tmp_path / "comparison.json").exists()
    text = cmp.format_comparison(result)
    assert "agent: KEEP" in text


def test_seed_set_reverts_when_test_split_does_not_improve(
    seed_records: dict[str, DatasetRecord],
) -> None:
    # On these seeds the extra (model-only) bug is in train only, so test recall is flat.
    names = [
        "contract-added-param",
        "removed-function-still-called",
        "method-renamed-keyword",
        "clean-param-with-default",
        "clean-callers-updated",
        "unhandled-env-parse",
    ]
    a, b = Variant(name="det"), Variant(name="agent", mode="agent")
    result = cmp.compare(
        [seed_records[name] for name in names],
        [a, b],
        _reviewers({"det": None, "agent": factory(True)}),
        runs=1,
    )
    assert result["summary"]["agent"]["train"]["recall"] == 1.0
    assert result["summary"]["det"]["train"]["recall"] == 0.5
    v = result["verdicts"]["agent"]
    assert not v["keep"] and "test recall did not improve" in v["keep_reason"]


def test_equal_cost_rule_rejects_costlier_winner(mixed_records: list[DatasetRecord]) -> None:
    same = Variant(name="same-family", mode="agent", family="anthropic")
    other = Variant(name="other-family", mode="agent", family="openai")
    pricey = cmp.compare(
        mixed_records,
        [same, other],
        _reviewers({"same-family": factory(False, 0.01), "other-family": factory(True, 0.05)}),
        runs=2,
        cost_tolerance=0.10,
    )
    ec = pricey["verdicts"]["other-family"]["equal_cost"]
    assert ec["winner"] == "candidate" and ec["adopt"] == "baseline" and ec["cost_unit"] == "usd"
    assert "over the 10% tolerance" in ec["reason"]

    cheap = cmp.compare(
        mixed_records,
        [same, other],
        _reviewers({"same-family": factory(False, 0.01), "other-family": factory(True, 0.0105)}),
        runs=2,
        cost_tolerance=0.10,
    )
    assert cheap["verdicts"]["other-family"]["equal_cost"]["adopt"] == "candidate"


def test_equal_cost_verdict_units() -> None:
    base = {
        "recall": 0.5,
        "stability": 1.0,
        "mean_usd_per_review": None,
        "mean_tokens_per_review": 100.0,
    }
    cand = {
        "recall": 0.9,
        "stability": 0.5,
        "mean_usd_per_review": None,
        "mean_tokens_per_review": 100.0,
    }
    v = cmp.equal_cost_verdict(base, cand, 0.1)
    assert v["winner"] is None and v["adopt"] == "baseline"  # lost stability
    cand["stability"] = 1.0
    v = cmp.equal_cost_verdict(base, cand, 0.1)
    assert v["adopt"] == "candidate" and v["cost_unit"] == "tokens"

    # A missing quote for one model never means that model was free.
    base["mean_usd_per_review"] = 0.02
    v = cmp.equal_cost_verdict(base, cand, 0.1)
    assert v["adopt"] == "candidate" and v["cost_unit"] == "tokens"
    cand["mean_tokens_per_review"] = None
    v = cmp.equal_cost_verdict(base, cand, 0.1)
    assert v["adopt"] == "baseline" and v["cost_unit"] == "unavailable"


def test_compare_needs_two_unique_variants(seed_records: dict[str, DatasetRecord]) -> None:
    with pytest.raises(ValueError):
        cmp.compare([], [Variant(name="a")], _reviewers({}))
    with pytest.raises(ValueError):
        cmp.compare([], [Variant(name="a"), Variant(name="a")], _reviewers({}))

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.seeds import SEEDS, build_seed
from areview.experiments import sweep as sw
from areview.experiments import variants
from areview.experiments.variants import Variant
from areview.llm.base import LLMNoResult, StageConfig, ToolSpec
from tests.fakes import ScriptedLLM
from tests.test_experiments_variants import PORT_BUG

PRICE = {"low": 0.01, "medium": 0.02, "high": 0.04, "xhigh": 0.08, "max": 0.16}


class EffortLLM(ScriptedLLM):
    """Finds the model-only bug from `high` effort up; cost grows with effort."""

    def __init__(self) -> None:
        self.effort: str | None = None
        super().__init__(
            {
                "find_context": {"selections": []},
                "analyze": self._analyze,
                "verify": self._verify,
            }
        )

    def _analyze(self, stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        self.effort = stage.effort
        found = stage.effort in ("high", "xhigh", "max")
        return {"candidates": [PORT_BUG] if found else []}

    def _verify(self, stage: StageConfig, user: str, tools: list[ToolSpec]) -> dict[str, Any]:
        assert stage.effort == self.effort  # verify swept with analyze
        return {"verdict": "confirmed", "is_nit": False, "reason": "r", "evidence": "e"}

    def usage_summary(self) -> dict[str, Any]:
        return {**super().usage_summary(), "usd": PRICE[self.effort or "low"]}


@pytest.fixture(scope="module")
def env_records(tmp_path_factory: pytest.TempPathFactory) -> list[DatasetRecord]:
    root = tmp_path_factory.mktemp("sweep")
    seed = next(s for s in SEEDS if s.name == "unhandled-env-parse")
    return [build_seed(replace(seed, name=f"env{i}", split="test"), root) for i in range(3)]


def _reviewer_for(v: Variant) -> Any:
    return variants.reviewer_for(v, lambda _: EffortLLM())


def test_sweep_marks_cheapest_adequate_level(env_records: list[DatasetRecord]) -> None:
    base = Variant(name="base", mode="agent", cheap_model="s", frontier_model="f")
    result = sw.sweep(env_records, base, _reviewer_for, runs=2)
    by = {r["level"]: r for r in result["levels"]}
    assert by["low"]["recall"] == 0.0 and by["max"]["recall"] == 1.0
    assert by["high"]["cost"] == pytest.approx(0.04) and by["max"]["cost"] == pytest.approx(0.16)
    assert [r["level"] for r in result["levels"] if r["adequate"]] == ["high", "xhigh", "max"]
    assert result["recommended"] == "high" and by["high"]["recommended"]
    assert result["best"] in ("high", "xhigh", "max")
    assert "<- recommended" in sw.format_sweep(result)


def test_sweep_validates_inputs(env_records: list[DatasetRecord]) -> None:
    with pytest.raises(ValueError):
        sw.sweep(env_records, Variant(name="d"), _reviewer_for)
    with pytest.raises(ValueError):
        sw.sweep(env_records, Variant(name="a", mode="agent"), _reviewer_for, levels=["ultra"])
    with pytest.raises(ValueError):
        sw.sweep([], Variant(name="a", mode="agent"), _reviewer_for, levels=["low"])


def test_sweep_does_not_recommend_incomplete_runs(env_records: list[DatasetRecord]) -> None:
    def reviewer(v: Variant) -> Any:
        return variants.reviewer_for(
            v, lambda _: ScriptedLLM({"find_context": LLMNoResult("no result")})
        )

    result = sw.sweep(env_records, Variant("agent", mode="agent"), reviewer, levels=["low"], runs=1)
    assert result["recommended"] is None and result["best"] is None
    assert result["levels"][0]["incomplete_runs"] == len(env_records)


def test_rerun_trigger_on_model_change(tmp_path: Path) -> None:
    state = tmp_path / "sweep.json"
    v1 = Variant(name="b", mode="agent", cheap_model="s", frontier_model="f-1")
    assert sw.needs_rerun(state, v1)
    sw.save(state, {"fingerprint": v1.fingerprint(), "recommended": "high"})
    assert not sw.needs_rerun(state, v1)
    assert not sw.needs_rerun(state, v1.with_effort(analyze="max"))  # effort is not the model
    assert sw.needs_rerun(state, replace(v1, frontier_model="f-2"))

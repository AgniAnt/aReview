"""Reviewer configurations as data (plan §11).

A `Variant` is one reviewer setup loaded from TOML or JSON:

    name = "agent-high"
    mode = "agent"              # "deterministic" | "agent"
    family = "openai"           # model-family label of the reviewer (D12)
    verifiers = 1               # >1 runs a voting panel per candidate (Q16)
    vote_threshold = 2          # confirmations needed; default: majority
    wiki = false                # caller maps this to ReviewOptions.extra_tools
    depth = 2
    max_findings = 10
    profiles = []               # specialised review passes (Q14), agent mode only

    [models]
    cheap = "small-model"       # find_context
    frontier = "big-model"     # analyze, default for verify
    verify = "other-model"     # optional independent verifier on the same gateway

    [effort]                    # omitted stages keep the pipeline default
    find_context = "low"
    analyze = "high"
    verify = "high"

Per-stage effort and the verifier panel are applied by `StageControlLLM`, a
wrapper around the real LLM, so the core pipeline needs no new options.
"""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from areview.agent.profiles import resolve as resolve_profiles
from areview.agent.review import ReviewOptions, ReviewRun, review
from areview.evaluation.dataset import DatasetRecord
from areview.impact.git import Repo
from areview.llm.base import LLM, StageConfig, ToolSpec, Trajectory

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
STAGES = ("find_context", "analyze", "verify")
MODES = ("deterministic", "agent")

LLMFactory = Callable[["Variant"], LLM]
ContextTools = Callable[["Variant", DatasetRecord], list[ToolSpec]]


@dataclass(frozen=True)
class Variant:
    name: str
    mode: str = "deterministic"
    cheap_model: str = ""
    frontier_model: str = ""
    family: str = ""
    effort: dict[str, str] = field(default_factory=dict)  # stage -> level
    verifiers: int = 1
    vote_threshold: int | None = None
    wiki: bool = False
    depth: int = 2
    max_findings: int = 10
    profiles: tuple[str, ...] = ()  # specialised review passes (Q14)
    notes: str = ""
    verify_model: str = ""

    def __post_init__(self) -> None:
        if (
            not self.name
            or self.name in (".", "..", "comparison.json")
            or any(sep in self.name for sep in ("/", "\\"))
        ):
            raise ValueError("variant name must be a single output directory name")
        if self.mode not in MODES:
            raise ValueError(f"{self.name}: mode must be one of {MODES}")
        for stage, level in self.effort.items():
            if stage not in STAGES:
                raise ValueError(f"{self.name}: unknown effort stage {stage!r}; use {STAGES}")
            if level not in EFFORT_LEVELS:
                raise ValueError(f"{self.name}: effort {level!r} not in {EFFORT_LEVELS}")
        resolve_profiles(self.profiles)
        if self.profiles and self.mode != "agent":
            raise ValueError(f"{self.name}: profiles need agent mode")
        if self.verifiers < 1:
            raise ValueError(f"{self.name}: verifiers must be >= 1")
        if self.vote_threshold is not None and not 1 <= self.vote_threshold <= self.verifiers:
            raise ValueError(f"{self.name}: vote_threshold must be in 1..verifiers")

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Variant:
        d = dict(d)
        models = d.pop("models", {}) or {}
        extra_models = set(models) - {"cheap", "frontier", "verify"}
        if extra_models:
            raise ValueError(f"[models] has unknown keys: {sorted(extra_models)}")
        if "cheap" in models:
            d["cheap_model"] = models["cheap"]
        if "frontier" in models:
            d["frontier_model"] = models["frontier"]
        if "verify" in models:
            d["verify_model"] = models["verify"]
        known = {f for f in cls.__dataclass_fields__}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"variant has unknown keys: {sorted(unknown)}")
        d["effort"] = {str(k): str(v) for k, v in (d.get("effort") or {}).items()}
        d["profiles"] = tuple(str(p) for p in d.get("profiles") or ())
        return cls(**d)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def fingerprint(self) -> str:
        """Identity of the models behind this variant; a change re-triggers the sweep (D7)."""
        raw = json.dumps(
            {
                "cheap": self.cheap_model,
                "frontier": self.frontier_model,
                "verify": self.verify_model or self.frontier_model,
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def with_effort(self, **levels: str) -> Variant:
        return replace(self, effort={**self.effort, **levels})

    @property
    def threshold(self) -> int:
        return self.vote_threshold or self.verifiers // 2 + 1


def load(path: Path) -> Variant:
    text = path.read_text()
    data = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    data.setdefault("name", path.stem)
    return Variant.from_dict(data)


class StageControlLLM:
    """Wraps an LLM: sets the variant's effort per stage and, when `verifiers > 1`,
    asks the verifier that many times and confirms only on `threshold` votes (Q16).

    Each panel call is a separate `run_tool_loop`, i.e. a fresh context (D1)."""

    def __init__(self, inner: LLM, effort: dict[str, str], verifiers: int = 1, threshold: int = 1):
        self.inner = inner
        self.effort = dict(effort)
        self.verifiers = verifiers
        self.threshold = threshold

    @property
    def trajectory(self) -> Trajectory:
        return self.inner.trajectory

    @trajectory.setter
    def trajectory(self, value: Trajectory) -> None:
        self.inner.trajectory = value

    def usage_summary(self) -> dict[str, Any]:
        return self.inner.usage_summary()

    def run_tool_loop(
        self, stage: StageConfig, system: str, user: str, tools: list[ToolSpec], terminal: ToolSpec
    ) -> dict[str, Any]:
        if stage.name in self.effort:
            stage = replace(stage, effort=self.effort[stage.name])
        if stage.name != "verify" or self.verifiers == 1:
            return self.inner.run_tool_loop(stage, system, user, tools, terminal)
        votes = [
            self.inner.run_tool_loop(stage, system, user, tools, terminal)
            for _ in range(self.verifiers)
        ]
        confirmed = [v for v in votes if v.get("verdict") == "confirmed"]
        tally = f"{len(confirmed)}/{self.verifiers} verifiers confirmed"
        if len(confirmed) >= self.threshold:
            chosen = dict(confirmed[0])
            chosen["is_nit"] = sum(bool(v.get("is_nit")) for v in confirmed) * 2 > len(confirmed)
        else:
            rejected = [v for v in votes if v.get("verdict") == "refuted"]
            chosen = dict((rejected or [v for v in votes if v not in confirmed] or votes)[0])
            if chosen.get("verdict") == "confirmed":
                chosen["verdict"] = "uncertain"
        chosen["reason"] = f"{tally}: {chosen.get('reason', '')}"
        return chosen


def options_for(variant: Variant, extra_tools: list[ToolSpec] | None = None) -> ReviewOptions:
    # Effort is applied per stage by StageControlLLM; analyze_effort stays None so the
    # pipeline does not copy the analyze level onto verify.
    return ReviewOptions(
        mode=variant.mode,
        depth=variant.depth,
        max_findings=variant.max_findings,
        profiles=variant.profiles,
        extra_tools=list(extra_tools or []),
    )


def run_variant(
    variant: Variant,
    record: DatasetRecord,
    llm_factory: LLMFactory | None,
    context_tools: ContextTools | None = None,
) -> ReviewRun:
    """Review one dataset record with `variant`. A fresh LLM per review keeps budgets
    and trajectories separate. `context_tools` supplies extra tools (e.g. the wiki
    when `variant.wiki` is set)."""
    if variant.wiki and context_tools is None:
        raise ValueError(f"{variant.name}: wiki mode needs a context provider")
    tools = context_tools(variant, record) if context_tools else []
    opts = options_for(variant, tools)
    opts.pr_description = str(record.meta.get("pr_description", ""))
    llm: LLM | None = None
    if variant.mode == "agent":
        if llm_factory is None:
            raise ValueError(f"{variant.name}: agent mode needs an LLM factory")
        llm = StageControlLLM(
            llm_factory(variant), variant.effort, variant.verifiers, variant.threshold
        )
    return review(Repo(Path(record.repo)), record.base_ref, record.head_ref, opts, llm)


def reviewer_for(
    variant: Variant, llm_factory: LLMFactory | None, context_tools: ContextTools | None = None
) -> Callable[[DatasetRecord], ReviewRun]:
    return lambda rec: run_variant(variant, rec, llm_factory, context_tools)


def live_llm_factory(variant: Variant) -> LLM:
    """OpenAI-compatible endpoint from the environment; the variant's model names override."""
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM

    cfg = LLMConfig.from_env(
        cheap_model=variant.cheap_model or None,
        frontier_model=variant.frontier_model or None,
        verify_model=variant.verify_model or None,
    )
    return OpenAICompatLLM(cfg)

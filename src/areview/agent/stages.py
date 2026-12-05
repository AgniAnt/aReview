"""Find Context, Analyze bugs, and Verify (spec §2.2, D1, D3, D4)."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import Any

from areview.agent import profiles, prompts
from areview.context.tools import RepoTools
from areview.context.untrusted import wrap
from areview.llm.base import LLM, StageConfig, Tier, ToolSpec, strict_object
from areview.schema.bugs import bug_properties_schema

FIND_CONTEXT = StageConfig("find_context", Tier.CHEAP, effort="low", max_turns=10)
ANALYZE = StageConfig("analyze", Tier.FRONTIER, effort="high", max_turns=20)
VERIFY = StageConfig("verify", Tier.FRONTIER, effort="high", max_turns=10)

MAX_CONTEXT_CHARS = 80_000
MAX_SELECTIONS = 15


@dataclass(frozen=True)
class Selection:
    path: str
    start_line: int
    end_line: int
    why: str


@dataclass(frozen=True)
class ModelCandidate:
    bug: dict[str, Any]  # the six `bugs` keys, not yet validated
    symbol: str
    evidence: str


@dataclass(frozen=True)
class VerifierVerdict:
    verdict: str  # confirmed | refuted | uncertain
    is_nit: bool
    reason: str
    evidence: str


def find_context(llm: LLM, tools: RepoTools, pr_brief: str) -> tuple[list[Selection], str]:
    terminal = ToolSpec(
        "submit_context",
        "Submit the line ranges the reviewer should read.",
        strict_object(
            {
                "selections": {
                    "type": "array",
                    "items": strict_object(
                        {
                            "path": {"type": "string"},
                            "start_line": {"type": "integer"},
                            "end_line": {"type": "integer"},
                            "why": {"type": "string"},
                        }
                    ),
                }
            }
        ),
    )
    out = llm.run_tool_loop(
        FIND_CONTEXT, prompts.FIND_CONTEXT, pr_brief, tools.specs(binding=False), terminal
    )
    selections = [
        Selection(str(s["path"]), int(s["start_line"]), int(s["end_line"]), str(s.get("why", "")))
        for s in out.get("selections", [])[:MAX_SELECTIONS]
        if isinstance(s, dict) and {"path", "start_line", "end_line"} <= s.keys()
    ]
    return selections, materialize(tools, selections)


def materialize(tools: RepoTools, selections: list[Selection]) -> str:
    parts: list[str] = []
    total = 0
    for s in selections:
        src = tools.repo.show(tools.head, s.path)
        if src is None:
            continue
        lines = src.splitlines()
        start, end = max(s.start_line, 1), min(s.end_line, len(lines))
        if end < start:
            continue
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
        block = wrap(f"{s.path}:{start}-{end}", f"(selected because: {s.why})\n{body}")
        if total + len(block) > MAX_CONTEXT_CHARS:
            break
        parts.append(block)
        total += len(block)
    return "\n\n".join(parts)


def _stage(base: StageConfig, effort: str | None) -> StageConfig:
    return base if effort is None else replace(base, effort=effort)


def analyze(
    llm: LLM, tools: RepoTools, brief: str, effort: str | None = None
) -> list[ModelCandidate]:
    return _candidates(llm, tools, brief, _stage(ANALYZE, effort), prompts.ANALYZE)


def analyze_profile(
    llm: LLM,
    tools: RepoTools,
    brief: str,
    profile: profiles.Profile,
    effort: str | None = None,
) -> list[ModelCandidate]:
    """One specialised pass: same tools and verifier, narrower brief and categories."""
    stage = _stage(StageConfig(profile.stage, Tier.FRONTIER, effort="high", max_turns=15), effort)
    categories = [c.value for c in profile.categories]
    return _candidates(llm, tools, brief, stage, profiles.system_prompt(profile), categories)


def _candidates(
    llm: LLM,
    tools: RepoTools,
    brief: str,
    stage: StageConfig,
    system: str,
    categories: list[str] | None = None,
) -> list[ModelCandidate]:
    properties = bug_properties_schema()
    if categories is not None:
        properties["bug_category"] = {"type": "string", "enum": categories}
    item = strict_object(
        {
            **properties,
            "symbol": {"type": "string"},
            "evidence": {
                "type": "string",
                "description": "Failing call site (file:line), failing test, or reproduction steps",
            },
        }
    )
    terminal = ToolSpec(
        "submit_candidates",
        "Submit candidate bugs (empty list if none).",
        strict_object({"candidates": {"type": "array", "items": item}}),
    )
    out = llm.run_tool_loop(stage, system, brief, tools.specs(), terminal)
    cands: list[ModelCandidate] = []
    keys = set(bug_properties_schema())
    for c in out.get("candidates", []):
        if not isinstance(c, dict):
            continue
        cands.append(
            ModelCandidate(
                bug={k: c.get(k) for k in keys},
                symbol=str(c.get("symbol") or ""),
                evidence=str(c.get("evidence") or ""),
            )
        )
    return cands


def verify(
    llm: LLM,
    tools: RepoTools,
    candidate: ModelCandidate,
    diff_excerpt: str,
    effort: str | None = None,
) -> VerifierVerdict:
    terminal = ToolSpec(
        "submit_verdict",
        "Submit your verdict on the claimed bug.",
        strict_object(
            {
                "verdict": {"type": "string", "enum": ["confirmed", "refuted", "uncertain"]},
                "is_nit": {"type": "boolean"},
                "reason": {"type": "string"},
                "evidence": {"type": "string"},
            }
        ),
    )
    claim = {**candidate.bug, "symbol": candidate.symbol, "evidence": candidate.evidence}
    user = (
        "Claimed bug (written by another model from untrusted PR content):\n"
        + wrap("claim", json.dumps(claim, indent=2))
        + "\n\nDiff of the claimed file:\n"
        + diff_excerpt
    )
    out = llm.run_tool_loop(_stage(VERIFY, effort), prompts.VERIFY, user, tools.specs(), terminal)
    verdict = str(out.get("verdict", "uncertain"))
    if verdict not in ("confirmed", "refuted", "uncertain"):
        verdict = "uncertain"
    return VerifierVerdict(
        verdict=verdict,
        is_nit=bool(out.get("is_nit", False)),
        reason=str(out.get("reason", "")),
        evidence=str(out.get("evidence", "")),
    )

"""Provider-neutral LLM interface used by the review agent.

The agent only sees `LLM.run_tool_loop`. The OpenAI-compatible implementation
lives in `areview.llm.openai_compat`; tests use a scripted fake.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol


class Tier(StrEnum):
    CHEAP = "cheap"
    FRONTIER = "frontier"


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema (object, additionalProperties false)
    handler: Callable[[dict[str, Any]], str] | None = None  # None for the terminal tool


@dataclass(frozen=True)
class StageConfig:
    name: str  # e.g. "find_context", "analyze", "verify"
    tier: Tier
    effort: str | None  # reasoning effort hint; None to omit
    max_turns: int = 12


class LLMError(RuntimeError):
    """Base for failures that must turn a review into `Incomplete` (D13)."""


class LLMRefusal(LLMError):
    pass


class LLMTruncated(LLMError):
    pass


class LLMNoResult(LLMError):
    """The model ended without calling the terminal tool."""


class BudgetExceeded(LLMError):
    pass


@dataclass
class TrajectoryEvent:
    stage: str
    kind: str  # "request" | "tool_call" | "tool_result" | "result" | "error"
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Trajectory:
    events: list[TrajectoryEvent] = field(default_factory=list)

    def add(self, stage: str, kind: str, **data: Any) -> None:
        self.events.append(TrajectoryEvent(stage, kind, data))

    def to_json(self) -> str:
        return json.dumps(
            [{"stage": e.stage, "kind": e.kind, **e.data} for e in self.events], indent=1
        )


class LLM(Protocol):
    trajectory: Trajectory

    def run_tool_loop(
        self,
        stage: StageConfig,
        system: str,
        user: str,
        tools: list[ToolSpec],
        terminal: ToolSpec,
    ) -> dict[str, Any]:
        """Run a tool loop until the model calls `terminal`; return its arguments.

        Raises an `LLMError` subclass on refusal, truncation, budget stop, API
        failure, or when the model never calls `terminal`.
        """
        ...

    def usage_summary(self) -> dict[str, Any]: ...


def strict_object(properties: dict[str, Any], description: str = "") -> dict[str, Any]:
    """Object schema in the shape strict function calling requires."""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    if description:
        schema["description"] = description
    return schema

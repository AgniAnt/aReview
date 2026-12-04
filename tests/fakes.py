"""Test doubles: a scripted LLM and a fake OpenAI client."""

from __future__ import annotations

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from areview.llm.base import LLMError, StageConfig, ToolSpec, Trajectory

Script = Callable[[StageConfig, str, list[ToolSpec]], dict[str, Any]]


class ScriptedLLM:
    """Returns terminal-tool arguments from a per-stage script; can call tools first."""

    def __init__(self, script: dict[str, Script | dict[str, Any] | Exception]) -> None:
        self.script = script
        self.trajectory = Trajectory()
        self.calls: list[str] = []

    def run_tool_loop(
        self, stage: StageConfig, system: str, user: str, tools: list[ToolSpec], terminal: ToolSpec
    ) -> dict[str, Any]:
        self.calls.append(stage.name)
        self.trajectory.add(stage.name, "request")
        action = self.script[stage.name]
        if isinstance(action, Exception):
            raise action
        if callable(action):
            return action(stage, user, tools)
        return action

    def usage_summary(self) -> dict[str, Any]:
        return {"calls": len(self.calls), "prompt_tokens": 10, "completion_tokens": 5, "usd": 0.01}


def tool(tools: list[ToolSpec], name: str) -> ToolSpec:
    return next(t for t in tools if t.name == name)


# --- fake OpenAI client --------------------------------------------------------


def tool_call(name: str, args: dict[str, Any], call_id: str = "c1") -> SimpleNamespace:
    return SimpleNamespace(
        id=call_id, type="function", function=SimpleNamespace(name=name, arguments=json.dumps(args))
    )


def completion(
    *,
    content: str | None = None,
    tool_calls: list[SimpleNamespace] | None = None,
    finish_reason: str = "stop",
    refusal: str | None = None,
    prompt: int = 100,
    completion_tokens: int = 20,
    cached: int = 0,
) -> SimpleNamespace:
    msg = SimpleNamespace(content=content, tool_calls=tool_calls, refusal=refusal)
    usage = SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=completion_tokens,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(message=msg, finish_reason=finish_reason)], usage=usage
    )


class FakeOpenAI:
    def __init__(self, responses: list[SimpleNamespace | Exception]) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> SimpleNamespace:
        self.requests.append(json.loads(json.dumps(kwargs, default=str)))
        if not self.responses:
            raise LLMError("fake client exhausted")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

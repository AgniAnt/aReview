from __future__ import annotations

from typing import Any

import pytest

from areview.llm.base import (
    BudgetExceeded,
    LLMNoResult,
    LLMRefusal,
    LLMTruncated,
    StageConfig,
    Tier,
    ToolSpec,
    strict_object,
)
from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM
from tests.fakes import FakeOpenAI, completion, tool_call

STAGE = StageConfig("analyze", Tier.FRONTIER, effort="high", max_turns=5)
TERMINAL = ToolSpec("submit", "submit", strict_object({"x": {"type": "integer"}}))


def echo_tool(log: list[dict[str, Any]]) -> ToolSpec:
    def handler(args: dict[str, Any]) -> str:
        log.append(args)
        return f"echo {args['q']}"

    return ToolSpec("echo", "echo", strict_object({"q": {"type": "string"}}), handler)


def make(responses: list[Any], **cfg: Any) -> tuple[OpenAICompatLLM, FakeOpenAI]:
    client = FakeOpenAI(responses)
    config = LLMConfig(cheap_model="cheap-m", frontier_model="big-m", **cfg)
    return OpenAICompatLLM(config, client=client), client


def test_tool_loop_runs_tools_then_returns_terminal_args() -> None:
    log: list[dict[str, Any]] = []
    llm, client = make(
        [
            completion(
                tool_calls=[tool_call("echo", {"q": "a"}, "1"), tool_call("echo", {"q": "b"}, "2")],
                finish_reason="tool_calls",
            ),
            completion(tool_calls=[tool_call("submit", {"x": 7})], finish_reason="tool_calls"),
        ]
    )
    out = llm.run_tool_loop(STAGE, "sys", "user", [echo_tool(log)], TERMINAL)
    assert out == {"x": 7}
    assert log == [{"q": "a"}, {"q": "b"}]
    first, second = client.requests
    assert first["model"] == "big-m"
    assert first["reasoning_effort"] == "high"
    assert first["tool_choice"] == "auto"
    assert all(t["function"]["strict"] is True for t in first["tools"])
    assert [t["function"]["name"] for t in first["tools"]] == ["echo", "submit"]
    roles = [m["role"] for m in second["messages"]]
    assert roles == ["system", "user", "assistant", "tool", "tool"]


def test_options_can_be_disabled_for_endpoints_that_reject_them() -> None:
    llm, client = make(
        [completion(tool_calls=[tool_call("submit", {"x": 1})])],
        strict_tools=False,
        send_effort=False,
    )
    llm.run_tool_loop(STAGE, "s", "u", [], TERMINAL)
    req = client.requests[0]
    assert "reasoning_effort" not in req
    assert "strict" not in req["tools"][0]["function"]


def test_refusal_raises_without_fallback() -> None:
    llm, _ = make([completion(refusal="I can't help with that")])
    with pytest.raises(LLMRefusal):
        llm.run_tool_loop(STAGE, "s", "u", [], TERMINAL)


def test_refusal_retries_once_on_fallback_model() -> None:
    llm, client = make(
        [
            completion(finish_reason="content_filter"),
            completion(tool_calls=[tool_call("submit", {"x": 2})]),
        ],
        fallback_model="fallback-m",
    )
    assert llm.run_tool_loop(STAGE, "s", "u", [], TERMINAL) == {"x": 2}
    assert [r["model"] for r in client.requests] == ["big-m", "fallback-m"]


def test_truncation_raises() -> None:
    llm, _ = make([completion(content="partial", finish_reason="length")])
    with pytest.raises(LLMTruncated):
        llm.run_tool_loop(STAGE, "s", "u", [], TERMINAL)


def test_nudges_once_then_fails() -> None:
    llm, client = make([completion(content="done!"), completion(content="still done")])
    with pytest.raises(LLMNoResult):
        llm.run_tool_loop(STAGE, "s", "u", [], TERMINAL)
    assert "Call the submit tool" in client.requests[1]["messages"][-1]["content"]


def test_bad_tool_arguments_are_reported_back() -> None:
    llm, client = make(
        [
            completion(tool_calls=[tool_call("echo", {"wrong": 1})]),
            completion(tool_calls=[tool_call("submit", {"x": 3})]),
        ]
    )
    assert llm.run_tool_loop(STAGE, "s", "u", [echo_tool([])], TERMINAL) == {"x": 3}
    assert "KeyError" in client.requests[1]["messages"][-1]["content"]


def test_token_budget_stops_the_run() -> None:
    llm, _ = make(
        [completion(tool_calls=[tool_call("echo", {"q": "a"})], prompt=900, completion_tokens=200)]
        * 3,
        max_total_tokens=1000,
    )
    with pytest.raises(BudgetExceeded):
        llm.run_tool_loop(STAGE, "s", "u", [echo_tool([])], TERMINAL)


def test_usd_accounting_and_cache_rate() -> None:
    llm, _ = make(
        [
            completion(
                tool_calls=[tool_call("submit", {"x": 1})],
                prompt=1_000_000,
                completion_tokens=100_000,
                cached=500_000,
            )
        ],
        prices={"big-m": (2.0, 10.0, 0.2)},
    )
    llm.run_tool_loop(STAGE, "s", "u", [], TERMINAL)
    u = llm.usage_summary()
    assert u["usd"] == pytest.approx(0.5 * 2.0 + 0.5 * 0.2 + 0.1 * 10.0)
    assert u["cache_hit_rate"] == 0.5


def test_config_requires_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AREVIEW_CHEAP_MODEL", raising=False)
    monkeypatch.delenv("AREVIEW_FRONTIER_MODEL", raising=False)
    with pytest.raises(ValueError):
        LLMConfig.from_env()
    monkeypatch.setenv("AREVIEW_CHEAP_MODEL", "a")
    monkeypatch.setenv("AREVIEW_FRONTIER_MODEL", "b")
    monkeypatch.setenv("AREVIEW_PRICES", '{"b": [1, 2, 0.1]}')
    cfg = LLMConfig.from_env(max_usd=3.0)
    assert cfg.prices["b"] == (1, 2, 0.1) and cfg.max_usd == 3.0

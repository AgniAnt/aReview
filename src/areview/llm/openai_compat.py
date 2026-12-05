"""LLM client for any OpenAI-compatible Chat Completions endpoint.

Configuration (environment variables; CLI flags override):

    AREVIEW_BASE_URL        endpoint base URL, e.g. https://host/v1  (else OPENAI_BASE_URL)
    AREVIEW_API_KEY         API key                                   (else OPENAI_API_KEY)
    AREVIEW_CHEAP_MODEL     model for context selection (required for agent mode)
    AREVIEW_FRONTIER_MODEL  model for bug analysis and verification (required)
    AREVIEW_FALLBACK_MODEL  optional frontier fallback after a refusal (plan §2.1 Q20)
    AREVIEW_STRICT_TOOLS    "1" (default) sends strict function schemas; "0" if unsupported
    AREVIEW_SEND_EFFORT     "1" (default) sends reasoning_effort; "0" if the endpoint rejects it
    AREVIEW_PRICES          optional JSON {"model": [input, output, cached_input]} in $/1M tokens

Spend control (D7): every run has a token cap, plus a dollar cap when prices
are known. Hitting either raises `BudgetExceeded`, which the agent turns into
"review incomplete" (D13).
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from typing import Any

import openai

from areview.llm.base import (
    BudgetExceeded,
    LLMError,
    LLMNoResult,
    LLMRefusal,
    LLMTruncated,
    StageConfig,
    Tier,
    ToolSpec,
    Trajectory,
)

MAX_COMPLETION_TOKENS = 16000
MAX_TOOL_RESULT_CHARS = 60_000


@dataclass
class LLMConfig:
    cheap_model: str
    frontier_model: str
    base_url: str | None = None
    api_key: str | None = None
    fallback_model: str | None = None
    strict_tools: bool = True
    send_effort: bool = True
    prices: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    max_total_tokens: int = 2_000_000
    max_usd: float | None = None
    timeout_s: float = 600.0
    verify_model: str | None = None

    @classmethod
    def from_env(cls, **overrides: Any) -> LLMConfig:
        env = os.environ
        prices_raw = env.get("AREVIEW_PRICES")
        prices = {k: tuple(v) for k, v in json.loads(prices_raw).items()} if prices_raw else {}
        values: dict[str, Any] = {
            "cheap_model": env.get("AREVIEW_CHEAP_MODEL", ""),
            "frontier_model": env.get("AREVIEW_FRONTIER_MODEL", ""),
            "base_url": env.get("AREVIEW_BASE_URL") or None,
            "api_key": env.get("AREVIEW_API_KEY") or None,
            "fallback_model": env.get("AREVIEW_FALLBACK_MODEL") or None,
            "verify_model": env.get("AREVIEW_VERIFY_MODEL") or None,
            "strict_tools": env.get("AREVIEW_STRICT_TOOLS", "1") != "0",
            "send_effort": env.get("AREVIEW_SEND_EFFORT", "1") != "0",
            "prices": prices,
        }
        values.update({k: v for k, v in overrides.items() if v is not None})
        cfg = cls(**values)
        if not cfg.cheap_model or not cfg.frontier_model:
            raise ValueError(
                "Set AREVIEW_CHEAP_MODEL and AREVIEW_FRONTIER_MODEL (or pass --cheap-model and "
                "--frontier-model) to run the agent."
            )
        return cfg

    def model_for(self, tier: Tier) -> str:
        return self.cheap_model if tier is Tier.CHEAP else self.frontier_model


@dataclass
class _Usage:
    prompt: int = 0
    completion: int = 0
    cached: int = 0
    usd: float = 0.0
    calls: int = 0
    by_model: dict[str, dict[str, float]] = field(default_factory=dict)


class OpenAICompatLLM:
    def __init__(self, config: LLMConfig, client: Any | None = None) -> None:
        self.config = config
        self.client = client or openai.OpenAI(
            base_url=config.base_url,
            api_key=config.api_key,
            timeout=config.timeout_s,
            max_retries=2,
        )
        self.trajectory = Trajectory()
        self._usage = _Usage()
        self._lock = threading.Lock()

    # --- budget ---------------------------------------------------------------

    def _record_usage(self, stage: str, model: str, usage: Any) -> None:
        if usage is None:
            return
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        details = getattr(usage, "prompt_tokens_details", None)
        cached = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
        usd = 0.0
        if model in self.config.prices:
            p_in, p_out, p_cached = self.config.prices[model]
            usd = ((prompt - cached) * p_in + cached * p_cached + completion * p_out) / 1e6
        with self._lock:
            u = self._usage
            u.prompt += prompt
            u.completion += completion
            u.cached += cached
            u.usd += usd
            u.calls += 1
            m = u.by_model.setdefault(
                model, {"prompt": 0, "completion": 0, "cached": 0, "usd": 0.0}
            )
            m["prompt"] += prompt
            m["completion"] += completion
            m["cached"] += cached
            m["usd"] += usd
            self.trajectory.add(
                stage,
                "usage",
                model=model,
                prompt=prompt,
                completion=completion,
                cached=cached,
                usd=usd,
            )

    def _check_budget(self) -> None:
        with self._lock:
            u = self._usage
            if u.prompt + u.completion >= self.config.max_total_tokens:
                raise BudgetExceeded(f"token cap {self.config.max_total_tokens} reached")
            if self.config.max_usd is not None and u.usd >= self.config.max_usd:
                raise BudgetExceeded(f"spend cap ${self.config.max_usd:.2f} reached")

    def usage_summary(self) -> dict[str, Any]:
        u = self._usage
        total_prompt = max(u.prompt, 1)
        return {
            "calls": u.calls,
            "prompt_tokens": u.prompt,
            "completion_tokens": u.completion,
            "cached_tokens": u.cached,
            "cache_hit_rate": round(u.cached / total_prompt, 3),
            "usd": round(u.usd, 4)
            if self.config.prices and u.by_model.keys() <= self.config.prices.keys()
            else None,
            "by_model": u.by_model,
        }

    # --- loop -----------------------------------------------------------------

    def _tool_defs(self, tools: list[ToolSpec]) -> list[dict[str, Any]]:
        out = []
        for t in tools:  # order is deterministic: callers pass a fixed list
            fn: dict[str, Any] = {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            }
            if self.config.strict_tools:
                fn["strict"] = True
            out.append({"type": "function", "function": fn})
        return out

    def _create(
        self,
        model: str,
        stage: StageConfig,
        messages: list[dict[str, Any]],
        tool_defs: list[dict[str, Any]],
    ) -> Any:
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "tools": tool_defs,
            "tool_choice": "auto",
            "max_completion_tokens": MAX_COMPLETION_TOKENS,
        }
        if self.config.send_effort and stage.effort:
            kwargs["reasoning_effort"] = stage.effort
        try:
            return self.client.chat.completions.create(**kwargs)
        except openai.BadRequestError as e:
            raise LLMError(f"bad request to {model}: {e.message}") from e
        except openai.AuthenticationError as e:
            raise LLMError(f"authentication failed for {model}") from e
        except openai.NotFoundError as e:
            raise LLMError(f"model or endpoint not found: {model}") from e
        except openai.RateLimitError as e:
            raise LLMError(f"rate limited on {model} after retries") from e
        except openai.APIStatusError as e:
            raise LLMError(f"API error {e.status_code} from {model}") from e
        except openai.APIConnectionError as e:
            raise LLMError(f"connection error to {model}: {e}") from e

    def run_tool_loop(
        self,
        stage: StageConfig,
        system: str,
        user: str,
        tools: list[ToolSpec],
        terminal: ToolSpec,
    ) -> dict[str, Any]:
        verifier = self.config.verify_model if stage.name == "verify" else None
        model = verifier or self.config.model_for(stage.tier)
        handlers = {t.name: t.handler for t in tools if t.handler}
        tool_defs = self._tool_defs([*tools, terminal])
        # Stable prefix first (system prompt, tools), volatile PR content last, so
        # endpoints with automatic prefix caching can reuse it (D7, P15).
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        nudged = False
        fell_back = False
        self.trajectory.add(stage.name, "request", model=model)

        for _turn in range(stage.max_turns):
            self._check_budget()
            resp = self._create(model, stage, messages, tool_defs)
            self._record_usage(stage.name, model, getattr(resp, "usage", None))
            if not resp.choices:
                raise LLMError(f"{model} returned no choices")
            choice = resp.choices[0]
            msg = choice.message

            if getattr(msg, "refusal", None) or choice.finish_reason == "content_filter":
                detail = getattr(msg, "refusal", None) or "content_filter"
                self.trajectory.add(stage.name, "refusal", model=model, detail=str(detail))
                fb = self.config.fallback_model
                if stage.tier is Tier.FRONTIER and fb and not verifier and not fell_back:
                    model, fell_back = fb, True
                    continue  # retry the same request once on the fallback model
                raise LLMRefusal(f"{model} refused: {detail}")
            if choice.finish_reason == "length":
                raise LLMTruncated(f"{model} hit the output limit in stage {stage.name}")

            calls = list(msg.tool_calls or [])
            assistant: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
            if calls:
                assistant["tool_calls"] = [
                    {
                        "id": c.id,
                        "type": "function",
                        "function": {"name": c.function.name, "arguments": c.function.arguments},
                    }
                    for c in calls
                ]
            messages.append(assistant)

            if not calls:
                if nudged:
                    raise LLMNoResult(f"{stage.name}: model ended without calling {terminal.name}")
                nudged = True
                messages.append(
                    {
                        "role": "user",
                        "content": f"Call the {terminal.name} tool now to submit your result.",
                    }
                )
                continue

            for c in calls:
                name = c.function.name
                try:
                    args = json.loads(c.function.arguments or "{}")
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be a JSON object")
                except ValueError as e:
                    messages.append(_tool_msg(c.id, f"error: invalid JSON arguments: {e}"))
                    continue
                self.trajectory.add(stage.name, "tool_call", tool=name, args=args)
                if name == terminal.name:
                    self.trajectory.add(stage.name, "result", args=args)
                    return args
                handler = handlers.get(name)
                if handler is None:
                    result = f"error: unknown tool '{name}'"
                else:
                    try:
                        result = handler(args)
                    except (KeyError, TypeError, ValueError) as e:
                        result = f"error: {type(e).__name__}: {e}"
                if len(result) > MAX_TOOL_RESULT_CHARS:
                    result = result[:MAX_TOOL_RESULT_CHARS] + "\n... (truncated)"
                messages.append(_tool_msg(c.id, result))

        raise LLMNoResult(f"{stage.name}: no {terminal.name} call within {stage.max_turns} turns")


def _tool_msg(call_id: str, content: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "content": content}

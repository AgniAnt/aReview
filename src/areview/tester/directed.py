"""Model-directed decision points for reviewed browser journeys (opt-in, off by default).

A flow on the target branch may name a plan (`plan = "..."` in `.areview/flows.toml`):
a closed set of steps with reviewed selectors, fixture values, preconditions, and
assertions. When directed mode is on, the only thing a decider (a model, held outside
the tester) may do is pick which permitted step runs next.

What crosses the decision boundary:
  in   the flow name, the steps already run, and one value per reviewed probe, taken
       from the words the plan lists for it, else "other" or "absent". Page text,
       addresses, and credentials never cross.
  out  one step id from the permitted list.

The permitted list is recomputed from the plan by whoever receives a request. Steps
run once each and a journey passes only when all of them have run and their
assertions held; the decider cannot skip one, end early, or give a verdict. Only the
base app is walked with the decider. Head repeats the base order, so a difference
comes from the code and head page state never reaches the model.

A refused, failed, or out-of-list choice, a state no step is permitted in, or a head
that cannot repeat the base order leaves the run incomplete, never passed and never a
regression. Only a failed assertion or action of a reviewed step is a regression.
"""

from __future__ import annotations

import json
import re
import select
import socket
import time
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from areview.impact.git import Repo
from areview.llm.base import LLM, StageConfig, Tier, ToolSpec, strict_object
from areview.tester.config import FlowConfig, FlowConfigError

ABSENT = "absent"  # the probe's element is not on the page
OTHER = "other"  # it is, with text the plan does not list
MAX_PLAN_CHARS = 32_000
MAX_FRAME = 8_192  # one request or reply on either side of the boundary
DECISIONS_LOG = "decisions.jsonl"
DRIVER_STEP_FAILED = 10  # driver exit code: a reviewed action or assertion did not hold
DECISION_KEY = "areview_decision"
REPORT_KEY = "areview_report"

_ID = r"^[a-z][a-z0-9-]{0,39}$"
_PATH = re.compile(r"^/(?!/)[A-Za-z0-9_/-]{0,100}$")  # a path on the app, never an address


def _app_path(value: str) -> str:
    if not _PATH.fullmatch(value):
        raise ValueError(f"{value!r} is not a plain path on the app under test")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Action(_Model):
    """Exactly one of: goto, click, fill (+ value), expect (+ equals or contains),
    clear_session. There is no way to name a script or another origin."""

    goto: str | None = None
    click: str | None = Field(default=None, min_length=1, max_length=200)
    fill: str | None = Field(default=None, min_length=1, max_length=200)
    value: str | None = Field(default=None, max_length=200)
    expect: str | None = Field(default=None, min_length=1, max_length=200)
    equals: str | None = Field(default=None, max_length=200)
    contains: str | None = Field(default=None, min_length=1, max_length=200)
    clear_session: bool = False

    @model_validator(mode="after")
    def _one_kind(self) -> Action:
        kinds = [self.goto, self.click, self.fill, self.expect, self.clear_session or None]
        if sum(k is not None for k in kinds) != 1:
            raise ValueError("an action is exactly one of goto, click, fill, expect, clear_session")
        if (self.value is not None) != (self.fill is not None):
            raise ValueError("`value` goes with `fill`, and `fill` needs it")
        wanted = (self.equals is not None) + (self.contains is not None)
        if wanted != (self.expect is not None):
            raise ValueError("`expect` needs exactly one of `equals` or `contains`")
        if self.goto is not None:
            _app_path(self.goto)
        return self


class Probe(_Model):
    id: str = Field(pattern=_ID)
    selector: str = Field(min_length=1, max_length=200)
    values: tuple[str, ...] = Field(min_length=1, max_length=16)

    @field_validator("values")
    @classmethod
    def _closed(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values) or {ABSENT, OTHER} & set(values):
            raise ValueError(f"probe values must be unique and not {ABSENT!r} or {OTHER!r}")
        if any(len(v) > 100 or v != " ".join(v.split()) for v in values):
            raise ValueError("probe values are short, with single spaces and none around them")
        return values


class Step(_Model):
    id: str = Field(pattern=_ID)
    description: str = Field(min_length=1, max_length=200)
    when: dict[str, str] = Field(default_factory=dict)  # probe id -> value it must show
    after: tuple[str, ...] = ()  # steps that must have run first
    actions: tuple[Action, ...] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def _ends_asserted(self) -> Step:
        if self.actions[-1].expect is None:
            raise ValueError(f"step {self.id!r} must end with an assertion (`expect`)")
        return self


class Plan(_Model):
    goal: str = Field(min_length=1, max_length=300)
    start: str = "/"
    probe: tuple[Probe, ...] = Field(min_length=1, max_length=8)
    step: tuple[Step, ...] = Field(min_length=1, max_length=12)

    @field_validator("start")
    @classmethod
    def _start_path(cls, value: str) -> str:
        return _app_path(value)

    @model_validator(mode="after")
    def _references(self) -> Plan:
        probes = {p.id: p for p in self.probe}
        if len(probes) != len(self.probe):
            raise ValueError("duplicate probe ids")
        seen: set[str] = set()
        for step in self.step:
            if step.id in seen:
                raise ValueError(f"duplicate step id {step.id!r}")
            if not set(step.after) <= seen:
                raise ValueError(f"step {step.id!r}: `after` may only name earlier steps")
            for name, value in step.when.items():
                if name not in probes or value not in (*probes[name].values, ABSENT):
                    raise ValueError(f"step {step.id!r}: `when` names an unknown probe or value")
            seen.add(step.id)
        return self

    def by_id(self, step_id: object) -> Step:
        for step in self.step:
            if step.id == step_id:
                return step
        raise KeyError(step_id)

    def observation(self, raw: object) -> dict[str, str]:
        """`raw` as an observation of this plan, or ValueError. Nothing else passes."""
        if not isinstance(raw, dict) or set(raw) != {p.id for p in self.probe}:
            raise ValueError("observation does not cover exactly the reviewed probes")
        out = {}
        for probe in self.probe:
            value = raw[probe.id]
            if not isinstance(value, str) or value not in (*probe.values, ABSENT, OTHER):
                raise ValueError(f"observation of {probe.id!r} is outside its listed values")
            out[probe.id] = value
        return out

    def history(self, raw: object) -> tuple[str, ...]:
        """`raw` as a list of steps that could have run in that order, or ValueError."""
        if not isinstance(raw, list):
            raise ValueError("step history is not a list")
        done: list[str] = []
        for item in raw:
            try:
                step = self.by_id(item)
            except KeyError:
                raise ValueError("step history names an unknown step") from None
            if step.id in done or not set(step.after) <= set(done):
                raise ValueError("step history repeats a step or breaks its order")
            done.append(step.id)
        return tuple(done)

    def permitted(self, done: Sequence[str], observation: dict[str, str]) -> tuple[str, ...]:
        return tuple(
            s.id
            for s in self.step
            if s.id not in done
            and set(s.after) <= set(done)
            and all(observation[name] == value for name, value in s.when.items())
        )


def parse_plan(text: str) -> Plan:
    if len(text) > MAX_PLAN_CHARS:
        raise ValueError(f"plan is over {MAX_PLAN_CHARS} characters")
    try:
        return Plan.model_validate(tomllib.loads(text))
    except (tomllib.TOMLDecodeError, ValidationError) as e:
        raise ValueError(str(e)) from e


def load_plans(repo: Repo, base: str, config: FlowConfig) -> dict[str, Plan]:
    """Plans of the flows that name one, read at the base commit like the flow map."""
    sha = repo.resolve(base)
    plans = {}
    for flow in config.functional_only().flow:
        if not flow.plan:
            continue
        text = repo.show(sha, flow.plan)
        if text is None:
            raise FlowConfigError(f"flow {flow.name!r}: plan {flow.plan!r} is not on base")
        try:
            plans[flow.name] = parse_plan(text)
        except ValueError as e:
            raise FlowConfigError(f"flow {flow.name!r}: invalid plan {flow.plan!r}: {e}") from e
    return plans


# --- deciders ------------------------------------------------------------------


class DecisionError(RuntimeError):
    """The journey cannot go on. The run is incomplete."""


@dataclass(frozen=True)
class Decision:
    flow: str
    done: tuple[str, ...]
    observation: dict[str, str]
    permitted: tuple[str, ...]


class Decider(Protocol):
    def choose(self, plan: Plan, decision: Decision) -> str: ...


def ask(decider: Decider, plan: Plan, decision: Decision) -> str:
    """The decider's choice, only if it is one of the permitted steps."""
    try:
        choice: object = decider.choose(plan, decision)
    except DecisionError:
        raise
    except Exception as e:  # noqa: BLE001 - any decider failure ends the run as incomplete
        raise DecisionError(f"decision failed: {type(e).__name__}: {e}"[:500]) from e
    if not isinstance(choice, str) or choice not in decision.permitted:
        raise DecisionError(f"rejected choice {repr(choice)[:80]}: not a permitted step")
    return choice


class FirstPermitted:
    """No model: the first permitted step. For checking plans offline."""

    def choose(self, plan: Plan, decision: Decision) -> str:
        return decision.permitted[0]


DECIDE = StageConfig("direct_flow", Tier.CHEAP, effort="low", max_turns=2)
PROMPT = """You choose the order of steps in a browser verification journey that maintainers \
reviewed. Each step is fixed: you cannot write or change one, add a value, name an address, \
or skip one for good. Assertions in the steps decide pass or fail; you give no verdict.

You are told the goal, a few observed state words, the steps already run, and the steps \
permitted now. Call choose_step once with one permitted step id. Prefer an order that \
exercises different state transitions."""


class LlmDecider:
    """Asks a model held by this process. The only tool is the closed-list choice."""

    def __init__(self, llm: LLM) -> None:
        self.llm = llm

    def choose(self, plan: Plan, decision: Decision) -> str:
        terminal = ToolSpec(
            "choose_step",
            "Choose the next step from the permitted list.",
            strict_object({"step": {"type": "string", "enum": list(decision.permitted)}}),
        )
        brief = json.dumps(
            {
                "flow": decision.flow,
                "goal": plan.goal,
                "observed": decision.observation,
                "already_run": list(decision.done),
                "permitted": [
                    {"step": s, "does": plan.by_id(s).description} for s in decision.permitted
                ],
            },
            indent=1,
        )
        out = self.llm.run_tool_loop(DECIDE, PROMPT, brief, [], terminal)
        return str(out.get("step"))


class StdioDecider:
    """Inside the tester: ask whoever holds the model, over the tester's own stdio.
    This needs no network, so the container keeps `--network none`."""

    def __init__(self, reader: IO[str], writer: IO[str]) -> None:
        self.reader, self.writer = reader, writer

    def choose(self, plan: Plan, decision: Decision) -> str:
        request = {
            "flow": decision.flow,
            "done": list(decision.done),
            "observation": decision.observation,
        }
        self.writer.write(json.dumps({DECISION_KEY: request}) + "\n")
        self.writer.flush()
        line = self.reader.readline(MAX_FRAME)
        if not line.endswith("\n"):
            raise DecisionError("the decision channel closed without a reply")
        reply = json.loads(line)
        if not isinstance(reply, dict) or set(reply) != {"step"}:
            raise DecisionError("malformed decision reply")
        return str(reply["step"])


# --- one attempt ---------------------------------------------------------------


@dataclass(frozen=True)
class Directed:
    plans: dict[str, Plan]
    decider: Decider


class Session:
    """The tester's side of one attempt: it picks the permitted steps, keeps the
    history, and records every choice. `replay` is the order base ran."""

    def __init__(
        self, flow: str, plan: Plan, decider: Decider, replay: Sequence[str] | None = None
    ) -> None:
        self.flow, self.plan, self.decider = flow, plan, decider
        self.replay = None if replay is None else tuple(replay)
        self.done: list[str] = []
        self.trace: list[dict[str, Any]] = []
        self.finished = False  # every step ran and the driver came back for more
        self.error = ""

    def answer(self, message: object) -> dict[str, Any]:
        if self.finished or not isinstance(message, dict) or set(message) != {"observation"}:
            raise DecisionError("unexpected message from the driver")
        try:
            observation = self.plan.observation(message["observation"])
        except ValueError as e:
            raise DecisionError(str(e)) from e
        if len(self.done) == len(self.plan.step):
            self.finished = True
            return {"finish": True}
        permitted = self.plan.permitted(self.done, observation)
        if self.replay is not None:
            step = self.replay[len(self.done)] if len(self.done) < len(self.replay) else ""
            if step not in permitted:
                raise DecisionError(
                    f"head cannot repeat the base order: {step!r} is not permitted in the "
                    "observed state"
                )
            source = "replay"
        elif not permitted:
            raise DecisionError("no approved step is permitted in the observed state")
        elif len(permitted) == 1:
            step, source = permitted[0], "only-permitted"
        else:
            decision = Decision(self.flow, tuple(self.done), observation, permitted)
            step, source = ask(self.decider, self.plan, decision), "decider"
        self.trace.append(
            {"observed": observation, "permitted": permitted, "chosen": step, "source": source}
        )
        self.done.append(step)
        return {"step": step}


class Channel:
    """A socket pair between a `Session` and the driver subprocess."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.near, self.far = socket.socketpair()  # `far` is inherited by the driver
        self._buffer = b""
        self._closed = False

    def serve(self, wait: float) -> None:
        """Answer whatever the driver sent within `wait` seconds. Raises DecisionError."""
        if self._closed:
            time.sleep(wait)
            return
        if not select.select([self.near], [], [], wait)[0]:
            return
        data = self.near.recv(MAX_FRAME)
        if not data:
            self._closed = True
            return
        self._buffer += data
        if len(self._buffer) > MAX_FRAME:
            raise DecisionError("driver message is too long")
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            try:
                message = json.loads(line)
            except ValueError as e:
                raise DecisionError("driver message is not JSON") from e
            self.near.sendall(json.dumps(self.session.answer(message)).encode() + b"\n")

    def close(self) -> None:
        self.near.close()
        self.far.close()

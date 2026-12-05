"""The side of the decision boundary that holds the model.

`converse` runs a tester process (in production, a `--network none` container with
`-i`) and answers its decision requests over its stdio. The tester is treated as
untrusted: the code under test shares its container. So a request carries only a flow
name, a step history, and listed observation words, each checked against the plans
this process read from the base commit; the permitted steps are recomputed here; and a
flow's history may only grow from the last choice, which bounds the calls to one per
step. Anything else ends the conversation as an error.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from areview.tester.directed import (
    DECISION_KEY,
    MAX_FRAME,
    REPORT_KEY,
    Decider,
    Decision,
    DecisionError,
    Plan,
    ask,
)


@dataclass
class Conversation:
    returncode: int | None = None
    report: dict[str, Any] | None = None
    decisions: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""  # when set, nothing the tester said can be used


class Broker:
    def __init__(self, plans: Mapping[str, Plan], decider: Decider) -> None:
        self.plans, self.decider = plans, decider
        self.decisions: list[dict[str, Any]] = []
        self._history: dict[str, tuple[str, ...]] = {}

    def reply(self, request: object) -> str:
        """The permitted step chosen for one request, or DecisionError."""
        if not isinstance(request, dict) or set(request) != {"flow", "done", "observation"}:
            raise DecisionError("malformed decision request")
        flow = request["flow"]
        if not isinstance(flow, str) or flow not in self.plans:
            raise DecisionError("decision request for a flow with no reviewed plan")
        plan = self.plans[flow]
        try:
            done = plan.history(request["done"])
            observation = plan.observation(request["observation"])
        except ValueError as e:
            raise DecisionError(str(e)) from e
        previous = self._history.get(flow, ())
        if done[: len(previous)] != previous:
            raise DecisionError("decision request rewinds or rewrites the step history")
        permitted = plan.permitted(done, observation)
        if len(permitted) < 2:
            raise DecisionError("decision request where there is nothing to decide")
        record: dict[str, Any] = {
            "flow": flow,
            "done": list(done),
            "observed": observation,
            "permitted": list(permitted),
        }
        self.decisions.append(record)
        step = ask(self.decider, plan, Decision(flow, done, observation, permitted))
        record["chosen"] = step
        self._history[flow] = (*done, step)
        return step


def _lines(fd: int, deadline: float, limit: int) -> Any:
    buffer = b""
    while True:
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            yield line
        if len(buffer) > limit:
            raise DecisionError("tester output exceeded its limit")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DecisionError("tester timed out")
        if not select.select([fd], [], [], remaining)[0]:
            continue
        chunk = os.read(fd, 65_536)
        if not chunk:
            if buffer:
                yield buffer
            return
        buffer += chunk


def converse(
    argv: Sequence[str],
    *,
    env: Mapping[str, str],
    plans: Mapping[str, Plan],
    decider: Decider,
    timeout_s: float,
    max_report_bytes: int,
    kill: Callable[[], None] = lambda: None,
) -> Conversation:
    """Run `tester run --directed stdio` and answer it until it reports. `kill` stops
    whatever `argv` started that would outlive it, such as a container."""
    broker = Broker(plans, decider)
    out = Conversation(decisions=broker.decisions)
    deadline = time.monotonic() + timeout_s
    with subprocess.Popen(
        argv,
        env=dict(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            for line in _lines(proc.stdout.fileno(), deadline, max_report_bytes):
                if out.report is not None or len(line) > max_report_bytes:
                    raise DecisionError("unexpected tester output")
                frame = json.loads(line)
                if not isinstance(frame, dict) or len(frame) != 1:
                    raise DecisionError("unexpected tester output")
                if isinstance(frame.get(REPORT_KEY), dict):
                    out.report = frame[REPORT_KEY]
                    continue
                if DECISION_KEY not in frame or len(line) > MAX_FRAME:
                    raise DecisionError("unexpected tester output")
                step = broker.reply(frame[DECISION_KEY])
                if time.monotonic() > deadline:
                    raise DecisionError("tester timed out")
                proc.stdin.write(json.dumps({"step": step}).encode() + b"\n")
            out.returncode = proc.wait(timeout=max(deadline - time.monotonic(), 1.0))
            if out.report is None:
                out.error = f"tester exited {out.returncode} without a report"
        except (DecisionError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            out.error = str(e)[:1000] or type(e).__name__
        finally:
            if proc.poll() is None:
                kill()
                proc.kill()
    return out

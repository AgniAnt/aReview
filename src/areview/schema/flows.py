"""Records shared by the review and the tester about which flows to run."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FlowChoice:
    """One approved flow the model-assisted selector asked to run. `name` is always a
    flow the target branch approved; `reason` is model text and stays in run records."""

    name: str
    reason: str

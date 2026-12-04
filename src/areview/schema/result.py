"""Review outcome: Complete or Incomplete (spec §2.2, D13).

`{"bugs": []}` means every decision-critical branch completed and found
nothing. A failed, refused, timed-out, or budget-capped run is `Incomplete`,
never an empty review.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum

from areview.schema.bugs import BugReport


class IncompleteReason(StrEnum):
    BRANCH_FAILED = "branch_failed"
    TIMEOUT = "timeout"
    BUDGET_REACHED = "budget_reached"
    REFUSAL = "refusal"
    MODEL_ERROR = "model_error"
    INVALID_OUTPUT = "invalid_output"


@dataclass(frozen=True)
class Complete:
    report: BugReport

    def to_json(self) -> str:
        return self.report.to_json()


@dataclass(frozen=True)
class Incomplete:
    reason: IncompleteReason
    detail: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {"status": "review_incomplete", "reason": self.reason.value, "detail": self.detail},
            indent=2,
        )


ReviewResult = Complete | Incomplete

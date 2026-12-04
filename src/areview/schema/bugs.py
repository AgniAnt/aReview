"""The review output contract (spec §4).

The JSON keys are fixed: downstream tooling and the tuning loop depend on them.
Do not rename, add, or remove keys without a spec revision (§12 Q17).
"""

from __future__ import annotations

import json
import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

LINE_REF = re.compile(r"^\d+(-\d+)?$")


class BugCategory(StrEnum):
    """Shipped `bug_category` values (§4.3; plan §2.1 Q3).

    A category ships only once something can produce it and the eval set has
    labels for it. `auth-regression`, `checkout-regression` (tester) and
    `known-incident-pattern` (living wiki) are added in later phases.
    """

    CONTRACT_MISMATCH = "contract-mismatch"
    MISSING_CALLER_UPDATE = "missing-caller-update"
    UNHANDLED_ERROR_PATH = "unhandled-error-path"
    LOGIC_ERROR = "logic-error"  # wrong result or crash on valid input; added from revert labelling
    AUTH_REGRESSION = "auth-regression"  # from the sign-in flow test (Phase 6)
    CHECKOUT_REGRESSION = "checkout-regression"  # from the purchase flow test (Phase 6)
    KNOWN_INCIDENT_PATTERN = "known-incident-pattern"  # repeats a wiki-recorded incident (Phase 7)
    SECURITY = "security"
    DATA_INTEGRITY = "data-integrity"


class Bug(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    changed_file: str = Field(min_length=1)
    changed_lines: str
    bug_category: BugCategory
    summary: str = Field(min_length=1)
    comment: str = Field(min_length=1)
    diff_fix_suggestion: str

    @field_validator("changed_file")
    @classmethod
    def _relative_path(cls, v: str) -> str:
        if v.startswith("/") or ".." in v.split("/"):
            raise ValueError("changed_file must be a repo-relative path")
        return v

    @field_validator("changed_lines")
    @classmethod
    def _line_ref(cls, v: str) -> str:
        if not LINE_REF.match(v):
            raise ValueError('changed_lines must look like "5" or "5-11"')
        start, end = parse_line_range(v)
        if start < 1 or end < start:
            raise ValueError("changed_lines range is invalid")
        return v

    @field_validator("diff_fix_suggestion")
    @classmethod
    def _fenced_diff(cls, v: str) -> str:
        s = v.strip()
        if not (s.startswith("```diff") and s.endswith("```")):
            raise ValueError("diff_fix_suggestion must be a fenced ```diff block")
        return v

    @property
    def line_range(self) -> tuple[int, int]:
        return parse_line_range(self.changed_lines)


class BugReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bugs: list[Bug]

    def to_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), indent=2)


def parse_line_range(ref: str) -> tuple[int, int]:
    if "-" in ref:
        a, b = ref.split("-", 1)
        return int(a), int(b)
    n = int(ref)
    return n, n


def format_line_range(start: int, end: int) -> str:
    return str(start) if start == end else f"{start}-{end}"


def ranges_overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def parse_report(text: str) -> BugReport:
    """Parse model or tool output strictly. Prose outside the JSON is rejected."""
    data = json.loads(text)
    return BugReport.model_validate(data)


def bug_properties_schema() -> dict[str, Any]:
    """JSON Schema for one `bugs` entry, hand-written for strict tool use.

    Strict tools need `additionalProperties: false` and every property listed in
    `required`; we avoid `$ref`/`$defs` so the schema stays flat.
    """
    return {
        "changed_file": {
            "type": "string",
            "description": "Repo-relative path of a file in the PR diff",
        },
        "changed_lines": {
            "type": "string",
            "description": 'Line or range in changed_file at head, e.g. "5" or "5-11"',
        },
        "bug_category": {"type": "string", "enum": [c.value for c in BugCategory]},
        "summary": {"type": "string", "description": "One sentence stating the defect"},
        "comment": {
            "type": "string",
            "description": "What breaks, where, and why. MUST name the failing call site, test, "
            "or reproduction.",
        },
        "diff_fix_suggestion": {
            "type": "string",
            "description": "A fenced ```diff code block with the suggested fix",
        },
    }

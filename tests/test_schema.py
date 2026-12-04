from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from areview.schema.bugs import Bug, BugReport, parse_report
from areview.schema.result import Complete, Incomplete, IncompleteReason

GOOD = {
    "changed_file": "calculator.py",
    "changed_lines": "5",
    "bug_category": "contract-mismatch",
    "summary": "Function signature changed without updating callers.",
    "comment": "callers at checkout.py:42 still pass two arguments",
    "diff_fix_suggestion": "```diff\n-a\n+b\n```",
}


def test_spec_example_round_trips() -> None:
    report = parse_report(json.dumps({"bugs": [GOOD]}))
    assert json.loads(report.to_json()) == {"bugs": [GOOD]}


@pytest.mark.parametrize(
    "patch",
    [
        {"extra_key": "x"},
        {"bug_category": "style"},
        {"changed_lines": 5},
        {"changed_lines": "5,7"},
        {"changed_lines": "9-3"},
        {"changed_file": "/abs/path.py"},
        {"changed_file": "../escape.py"},
        {"diff_fix_suggestion": "just change it"},
        {"summary": ""},
    ],
)
def test_rejects_contract_violations(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Bug.model_validate({**GOOD, **patch})


def test_rejects_extra_top_level_key_and_prose() -> None:
    with pytest.raises(ValidationError):
        BugReport.model_validate({"bugs": [], "notes": "x"})
    with pytest.raises(json.JSONDecodeError):
        parse_report('Here are the bugs: {"bugs": []}')


def test_line_range() -> None:
    assert Bug.model_validate({**GOOD, "changed_lines": "5-11"}).line_range == (5, 11)


def test_incomplete_is_never_an_empty_review() -> None:
    out = json.loads(Incomplete(IncompleteReason.REFUSAL, "x").to_json())
    assert out["status"] == "review_incomplete"
    assert "bugs" not in out
    assert json.loads(Complete(BugReport(bugs=[])).to_json()) == {"bugs": []}

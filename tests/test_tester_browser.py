"""Browser verification of the example app (plan §8 exit criteria), by the scripted
flows and by the reviewed plans with a scripted model directing them.

Needs the `browser` extra and `playwright install chromium`; skipped otherwise. CI
runs it in its own job, where a skip is turned into a failure.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import ModuleType

import pytest

from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM
from areview.tester.directed import Decision, LlmDecider, Plan
from tests.fake_services import ModelState, create_model_app, serve

VERIFY = Path(__file__).resolve().parents[1] / "examples" / "flows" / "verify_browser.py"
REQUIRED = os.environ.get("AREVIEW_REQUIRE_BROWSER") == "1"


def _chromium_problem() -> str:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            playwright.chromium.launch().close()
    except Exception as e:  # noqa: BLE001 - any failure means the browser is unavailable
        return f"{type(e).__name__}: {str(e).splitlines()[0]}"
    return ""


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("areview_verify_browser", VERIFY)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def chromium() -> None:
    problem = _chromium_problem()
    if problem and not REQUIRED:
        pytest.skip(f"no browser: {problem}")
    assert not problem


def test_clean_runs_pass_and_planted_regressions_are_caught_with_artifacts(
    chromium: None, tmp_path: Path
) -> None:
    results = _load().verify(tmp_path / "out", clean_runs=3)
    assert results["ok"], results
    assert len(results["clean"]) == 3 and len(results["regressions"]) == 3


def test_model_directed_runs_pass_clean_and_catch_planted_regressions(
    chromium: None, tmp_path: Path
) -> None:
    """The real `openai` SDK against the scripted service, which takes the last permitted
    step each time."""
    state = ModelState()
    with serve(create_model_app(state)) as url:
        llm = OpenAICompatLLM(LLMConfig("scripted", "scripted", base_url=f"{url}/v1", api_key="k"))
        results = _load().verify(tmp_path / "out", clean_runs=3, decider=lambda _: LlmDecider(llm))
    assert results["ok"], results
    assert len(results["clean"]) == 3 and len(results["regressions"]) == 3
    for row in results["clean"]:
        for attempts in row["orders"].values():
            [base, head] = attempts
            assert base[1:] == head[1:] and base[:1] == ["base"] and head[:1] == ["head"]
    offered = [[t["function"]["name"] for t in r["body"]["tools"]] for r in state.requests]
    assert offered and all(tools == ["choose_step"] for tools in offered)
    sent = json.dumps([r["body"]["messages"] for r in state.requests])
    assert "wonderland" not in sent and "http://" not in sent  # no values, no addresses


class Prefer:
    def __init__(self, *order: str) -> None:
        self.order = order

    def choose(self, plan: Plan, decision: Decision) -> str:
        return next(step for step in self.order if step in decision.permitted)


# Between them: both sign-in orders and all four checkout orders the plans allow.
ORDERS = [
    ("refuse-wrong-password", "refuse-empty-checkout", "add-two-teas", "add-mug"),
    ("sign-in", "refuse-empty-checkout", "add-mug", "add-two-teas"),
    ("sign-in", "add-two-teas", "add-mug", "check-out", "refuse-empty-checkout"),
    ("sign-in", "add-mug", "add-two-teas", "check-out", "refuse-empty-checkout"),
]


def test_every_order_the_example_plans_allow_passes_on_a_clean_app(
    chromium: None, tmp_path: Path
) -> None:
    verify = _load()
    repo = tmp_path / "app"
    base = verify.build_fixture(repo)
    head = verify.change(repo, base, "app/web.py", '"""The browser pages', '"""Browser pages')
    walked: dict[str, set[tuple[str, ...]]] = {}
    for n, order in enumerate(ORDERS):
        report, _ = verify.test_app(repo, base, head, tmp_path / f"out-{n}", Prefer(*order))
        assert report["incomplete"] is None and report["findings"] == [], report
        for flow, attempts in verify.orders(report).items():
            walked.setdefault(flow, set()).add(tuple(attempts[0][1:]))
    assert {flow: len(found) for flow, found in walked.items()} == {
        "signin-flow": 2,
        "checkout-flow": 4,
    }


def test_a_rejected_choice_in_a_real_browser_run_is_incomplete(
    chromium: None, tmp_path: Path
) -> None:
    verify = _load()
    repo = tmp_path / "app"
    base = verify.build_fixture(repo)
    head = verify.change(repo, base, "app/auth.py", '"""Sign-in logic', '"""Login logic')

    class OffList:
        def choose(self, plan: Plan, decision: Decision) -> str:
            return "delete-account"

    report, _ = verify.test_app(repo, base, head, tmp_path / "out", OffList())
    assert "rejected choice" in report["incomplete"] and report["findings"] == []

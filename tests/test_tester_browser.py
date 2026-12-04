"""Browser verification of the example app (plan §8 exit criteria).

Needs the `browser` extra and `playwright install chromium`; skipped otherwise. CI
runs it in its own job, where a skip is turned into a failure.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import ModuleType

import pytest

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


def test_clean_runs_pass_and_planted_regressions_are_caught_with_artifacts(tmp_path: Path) -> None:
    problem = _chromium_problem()
    if problem and not REQUIRED:
        pytest.skip(f"no browser: {problem}")
    assert not problem
    results = _load().verify(tmp_path / "out", clean_runs=3)
    assert results["ok"], results
    assert len(results["clean"]) == 3 and len(results["regressions"]) == 3

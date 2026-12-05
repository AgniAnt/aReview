"""Shared recorder for browser verification flows (Playwright, headless Chromium).

Writes into ARTIFACT_DIR as it goes:
  <flow>.log        step and assertion log
  steps.json        every step and assertion with its outcome
  NN-<step>.png     a screenshot after each step, including the failing one
  video/*.webm      a recording of the whole session
  trace.zip         a Playwright trace (`playwright show-trace trace.zip`)
  requests.jsonl    one line per request (read by the aReview scope monitor)
  result.json       {"passed": bool, "failed_step": "..."}

Requests to any origin other than BASE_URL are logged and aborted. The trace holds
form values, so flows must use fixture credentials only.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Page, Request, Route, expect, sync_playwright

TIMEOUT_MS = 5_000
NETWORK_SCHEMES = {"http", "https", "ws", "wss"}


class StepFailed(Exception):
    pass


class BrowserRecorder:
    def __init__(self, flow: str, page: Page, directory: Path) -> None:
        self.flow = flow
        self.page = page
        self.dir = directory
        self.step = ""
        self.steps: list[dict[str, Any]] = []

    def log(self, message: str) -> None:
        with (self.dir / f"{self.flow}.log").open("a") as fh:
            fh.write(message + "\n")

    def begin(self, step: str) -> None:
        if self.step:
            self.screenshot()
        self.step = step
        self.steps.append({"step": step, "assertions": []})
        self.log(f"STEP {step}")

    def check(self, what: str, assertion: Callable[[], None]) -> None:
        try:
            assertion()
            ok = True
        except AssertionError:
            ok = False
        self.steps[-1]["assertions"].append({"assert": what, "ok": ok})
        self.log(f"  assert {what}: {'ok' if ok else 'FAILED'}")
        self._dump()
        if not ok:
            raise StepFailed(f"{self.step}: expected {what}")

    def text(self, selector: str, wanted: str) -> None:
        self.check(
            f"{selector} reads {wanted!r}",
            lambda: expect(self.page.locator(selector)).to_have_text(wanted, timeout=TIMEOUT_MS),
        )

    def screenshot(self) -> None:
        slug = re.sub(r"[^a-z0-9]+", "-", self.step.lower()).strip("-")
        self.page.screenshot(path=self.dir / f"{len(self.steps):02d}-{slug}.png")

    def _dump(self) -> None:
        (self.dir / "steps.json").write_text(
            json.dumps({"flow": self.flow, "steps": self.steps}, indent=2)
        )


def run(flow: str, steps: Callable[[BrowserRecorder], None]) -> int:
    base = os.environ["BASE_URL"].rstrip("/")
    directory = Path(os.environ["ARTIFACT_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    origin = urlsplit(base)[:2]
    requests = (directory / "requests.jsonl").open("a")

    def record(request: Request) -> None:
        if urlsplit(request.url).scheme in NETWORK_SCHEMES:
            requests.write(json.dumps({"method": request.method, "url": request.url}) + "\n")
            requests.flush()

    def guard(route: Route) -> None:
        if urlsplit(route.request.url)[:2] == origin:
            route.continue_()
        else:
            route.abort()

    failed = ""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-dev-shm-usage"])
        context = browser.new_context(base_url=base, record_video_dir=directory / "video")
        context.set_default_timeout(TIMEOUT_MS)
        context.on("request", record)
        context.route("**/*", guard)
        context.tracing.start(screenshots=True, snapshots=True)
        recorder = BrowserRecorder(flow, context.new_page(), directory)
        recorder.log(f"flow {flow} against {base}")
        recorder.log(f"scope: {os.environ.get('AREVIEW_SCOPE', '')}")
        try:
            steps(recorder)
        except StepFailed as e:
            failed = str(e)
        except Exception as e:  # noqa: BLE001 - a crash in a step is a failed step
            failed = f"{recorder.step}: {type(e).__name__}: {str(e).splitlines()[0]}"
        finally:
            try:
                recorder.screenshot()
            finally:
                context.tracing.stop(path=directory / "trace.zip")
                context.close()  # flushes the video
                browser.close()
                requests.close()
    recorder.log(f"FAILED {failed}" if failed else "PASSED")
    (directory / "result.json").write_text(
        json.dumps({"passed": not failed, "failed_step": failed}) + "\n"
    )
    if failed:
        print(f"FAILED STEP: {failed}", file=sys.stderr)
    return 1 if failed else 0

"""Carry out reviewed plan steps in headless Chromium, in the order the tester says.

Started by the tester (`areview.tester.flows.run_flow`) with BASE_URL, ARTIFACT_DIR,
AREVIEW_FLOW, AREVIEW_PLAN (the base branch's plan as JSON), and AREVIEW_DECIDE_FD
(a socket to the tester). It runs no code from the reply: a reply names a step of the
plan, nothing else. Evidence matches the scripted browser flows: a step log,
steps.json, a screenshot per step, a video, a Playwright trace, and requests.jsonl.

Exit 0: every step ran and held. Exit DRIVER_STEP_FAILED: a reviewed action or
assertion did not hold. Any other exit: the journey could not be driven.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

from areview.tester.directed import ABSENT, DRIVER_STEP_FAILED, MAX_FRAME, OTHER, Action, Plan

TIMEOUT_MS = 5_000
NETWORK_SCHEMES = {"http", "https", "ws", "wss"}
COULD_NOT_DRIVE = 2


class StepFailed(Exception):
    pass


class Surface(Protocol):
    """What a plan can do to a page. `click`, `fill`, and `expect` raise StepFailed."""

    def goto(self, path: str) -> None: ...
    def click(self, selector: str) -> None: ...
    def fill(self, selector: str, value: str) -> None: ...
    def expect(self, selector: str, wanted: str, exact: bool) -> None: ...
    def clear_session(self) -> None: ...
    def read(self, selector: str) -> str | None: ...
    def snapshot(self, name: str) -> None: ...


def observe(plan: Plan, surface: Surface) -> dict[str, str]:
    """One listed word per probe. Page text that is not listed is never passed on."""
    out = {}
    for probe in plan.probe:
        text = surface.read(probe.selector)
        if text is None:
            out[probe.id] = ABSENT
        else:
            out[probe.id] = text if text in probe.values else OTHER
    return out


def _perform(surface: Surface, action: Action) -> None:
    if action.goto is not None:
        surface.goto(action.goto)
    elif action.click is not None:
        surface.click(action.click)
    elif action.fill is not None:
        surface.fill(action.fill, action.value or "")
    elif action.expect is not None:
        exact = action.equals is not None
        surface.expect(action.expect, (action.equals if exact else action.contains) or "", exact)
    else:
        surface.clear_session()


def drive(
    plan: Plan,
    surface: Surface,
    exchange: Callable[[dict[str, Any]], dict[str, Any]],
    log: Callable[[str], None],
) -> str:
    """Run steps until the tester says finish. Returns the failed step, or ""."""
    surface.goto(plan.start)
    while True:
        reply = exchange({"observation": observe(plan, surface)})
        if reply == {"finish": True}:
            return ""
        step = plan.by_id(reply.get("step"))  # anything but a plan step raises
        log(f"STEP {step.id}")
        try:
            for action in step.actions:
                log("  " + json.dumps(action.model_dump(exclude_defaults=True)))
                _perform(surface, action)
        except StepFailed as e:
            surface.snapshot(step.id)
            return f"{step.id}: {e}"
        surface.snapshot(step.id)


class _Browser:
    def __init__(self, page: Any, context: Any, directory: Path) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
        from playwright.sync_api import expect

        self.page, self.context, self.dir = page, context, directory
        self._timeout: type[Exception] = PlaywrightTimeout
        self._expect: Any = expect
        self.shots = 0

    def goto(self, path: str) -> None:
        self.page.goto(path)

    def click(self, selector: str) -> None:
        try:
            self.page.locator(selector).click()
        except self._timeout:
            raise StepFailed(f"could not click {selector}") from None

    def fill(self, selector: str, value: str) -> None:
        try:
            self.page.locator(selector).fill(value)
        except self._timeout:
            raise StepFailed(f"could not fill {selector}") from None

    def expect(self, selector: str, wanted: str, exact: bool) -> None:
        check = self._expect(self.page.locator(selector))
        try:
            (check.to_have_text if exact else check.to_contain_text)(wanted, timeout=TIMEOUT_MS)
        except AssertionError:
            verb = "to read" if exact else "to contain"
            raise StepFailed(f"expected {selector} {verb} {wanted!r}") from None

    def clear_session(self) -> None:
        self.context.clear_cookies()
        self.page.evaluate("localStorage.clear(); sessionStorage.clear()")  # fixed script

    def read(self, selector: str) -> str | None:
        found = self.page.locator(selector)
        if found.count() == 0:
            return None
        return " ".join((found.first.text_content() or "").split())

    def snapshot(self, name: str) -> None:
        self.shots += 1
        self.page.screenshot(path=self.dir / f"{self.shots:02d}-{name}.png")


def _run(plan: Plan, flow: str, base: str, directory: Path, channel: socket.socket) -> str:
    from playwright.sync_api import sync_playwright

    stream = channel.makefile("rwb")

    def exchange(message: dict[str, Any]) -> dict[str, Any]:
        stream.write(json.dumps(message).encode() + b"\n")
        stream.flush()
        reply = json.loads(stream.readline(MAX_FRAME))
        if not isinstance(reply, dict):
            raise ValueError("reply is not an object")
        return reply

    def log(message: str) -> None:
        with (directory / f"{flow}.log").open("a") as fh:
            fh.write(message + "\n")

    origin = urlsplit(base)[:2]
    requests = (directory / "requests.jsonl").open("a")

    def record(request: Any) -> None:
        if urlsplit(request.url).scheme in NETWORK_SCHEMES:
            requests.write(json.dumps({"method": request.method, "url": request.url}) + "\n")
            requests.flush()

    def guard(route: Any) -> None:
        if urlsplit(route.request.url)[:2] == origin:
            route.continue_()
        else:
            route.abort()

    with requests, sync_playwright() as playwright:
        browser = playwright.chromium.launch(args=["--disable-dev-shm-usage"])
        context = browser.new_context(base_url=base, record_video_dir=directory / "video")
        context.set_default_timeout(TIMEOUT_MS)
        context.on("request", record)
        context.route("**/*", guard)
        context.tracing.start(screenshots=True, snapshots=True)
        surface = _Browser(context.new_page(), context, directory)
        log(f"flow {flow} (directed) against {base}")
        try:
            failed = drive(plan, surface, exchange, log)
        finally:
            with suppress(Exception):  # keep the original failure
                surface.snapshot("end")
            context.tracing.stop(path=directory / "trace.zip")
            context.close()  # flushes the video
            browser.close()
    log(f"FAILED {failed}" if failed else "PASSED")
    return failed


def main() -> int:
    plan = Plan.model_validate_json(os.environ["AREVIEW_PLAN"])
    directory = Path(os.environ["ARTIFACT_DIR"])
    directory.mkdir(parents=True, exist_ok=True)
    channel = socket.socket(fileno=int(os.environ["AREVIEW_DECIDE_FD"]))
    try:
        with channel:
            failed = _run(
                plan,
                os.environ["AREVIEW_FLOW"],
                os.environ["BASE_URL"].rstrip("/"),
                directory,
                channel,
            )
    except Exception as e:  # noqa: BLE001 - reported as "could not drive", never as a result
        print(f"could not drive the journey: {type(e).__name__}: {e}", file=sys.stderr)
        return COULD_NOT_DRIVE
    (directory / "result.json").write_text(
        json.dumps({"passed": not failed, "failed_step": failed}) + "\n"
    )
    if failed:
        print(f"FAILED STEP: {failed}", file=sys.stderr)
    return DRIVER_STEP_FAILED if failed else 0


if __name__ == "__main__":
    sys.exit(main())

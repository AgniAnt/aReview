"""Shared recorder for verification flows (stdlib only).

Each step makes HTTP calls through `Recorder.request`, which only allows the
BASE_URL host, and asserts state with `Recorder.check`. The recorder writes, as it
goes, into ARTIFACT_DIR:
  <flow>.log        human-readable step log
  trace.json        every request/response and assertion, per step
  requests.jsonl    one line per request (read by the aReview scope monitor)
  result.json       {"passed": bool, "failed_step": "..."}
"""

from __future__ import annotations

import json
import os
import sys
import time
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class StepFailed(Exception):
    pass


class Recorder:
    def __init__(self, flow: str) -> None:
        self.flow = flow
        self.base_url = os.environ["BASE_URL"].rstrip("/")
        self.dir = Path(os.environ["ARTIFACT_DIR"])
        self.dir.mkdir(parents=True, exist_ok=True)
        self.step = ""
        self.trace: list[dict[str, Any]] = []
        self._log = (self.dir / f"{flow}.log").open("a")
        self._requests = (self.dir / "requests.jsonl").open("a")
        self.log(f"flow {flow} against {self.base_url}")
        if scope := os.environ.get("AREVIEW_SCOPE"):
            self.log(f"scope: {scope}")

    def log(self, msg: str) -> None:
        self._log.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        self._log.flush()

    def begin(self, step: str) -> None:
        self.step = step
        self.trace.append({"step": step, "events": []})
        self.log(f"STEP {step}")
        self._dump_trace()

    def request(
        self, method: str, path: str, body: dict[str, Any] | None = None, token: str = ""
    ) -> tuple[int, dict[str, Any]]:
        url = self.base_url + path
        # Scope: the flow only talks to the app under test.
        target = urlsplit(url)
        if target.netloc != urlsplit(self.base_url).netloc or target.scheme != "http":
            raise StepFailed(f"refusing out-of-scope request to {url}")
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._requests.write(json.dumps({"method": method, "url": url}) + "\n")
        self._requests.flush()
        with closing(HTTPConnection(target.hostname or "", target.port, timeout=10)) as conn:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            status, raw = response.status, response.read()
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            payload = {"raw": raw.decode(errors="replace")[:500]}
        event = {"request": {"method": method, "path": path, "body": _redact(body)}}
        event["response"] = {"status": status, "body": payload}
        self.trace[-1]["events"].append(event)
        self.log(f"  {method} {path} -> {status}")
        self._dump_trace()
        return status, payload if isinstance(payload, dict) else {"value": payload}

    def check(self, ok: bool, what: str) -> None:
        self.trace[-1]["events"].append({"assert": what, "ok": bool(ok)})
        self.log(f"  assert {what}: {'ok' if ok else 'FAILED'}")
        self._dump_trace()
        if not ok:
            raise StepFailed(f"{self.step}: expected {what}")

    def finish(self, passed: bool, failed_step: str = "") -> int:
        (self.dir / "result.json").write_text(
            json.dumps({"passed": passed, "failed_step": failed_step}) + "\n"
        )
        self.log("PASSED" if passed else f"FAILED {failed_step}")
        self._log.close()
        self._requests.close()
        if not passed:
            print(f"FAILED STEP: {failed_step}", file=sys.stderr)
        return 0 if passed else 1

    def _dump_trace(self) -> None:
        (self.dir / "trace.json").write_text(
            json.dumps({"flow": self.flow, "steps": self.trace}, indent=2)
        )


def _redact(body: dict[str, Any] | None) -> dict[str, Any] | None:
    if body is None:
        return None
    return {k: ("***" if "password" in k else v) for k, v in body.items()}


def run(flow: str, steps: Any) -> int:
    rec = Recorder(flow)
    try:
        steps(rec)
    except StepFailed as e:
        return rec.finish(False, str(e))
    except Exception as e:  # noqa: BLE001 - a crash in a step is a failed step
        return rec.finish(False, f"{rec.step}: {type(e).__name__}: {e}")
    return rec.finish(True)

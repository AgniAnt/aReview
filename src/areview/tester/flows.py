"""Flow selection and execution.

A flow is selected when a changed path matches one of its globs, or when a
suspected behaviour from Analyze bugs names it (plan §8, G2): its name, one of its
trigger words, or a file path matching its globs.

A flow runs as a subprocess with BASE_URL, ARTIFACT_DIR, AREVIEW_SCOPE and
AREVIEW_SKILL set, from the base checkout (so flow scripts also come from base),
under a timeout and the scope monitor. Exit code 0 means pass. A flow may write
`result.json` ({"passed": bool, "failed_step": "..."}) to name the failing step.
Everything else it writes to ARTIFACT_DIR (logs, screenshots, video, traces) is
evidence.

Given a directed `Session`, the attempt runs areview's own driver over the flow's
reviewed plan instead of `flow.command`. Only a failed reviewed step counts as a
failure; a decision that could not be made, or a journey that could not be driven, is
an `error`, which makes the run incomplete.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from areview.tester.config import FlowConfig, FlowSpec, expand
from areview.tester.devserver import child_env, kill_group
from areview.tester.directed import (
    DECISIONS_LOG,
    DRIVER_STEP_FAILED,
    Channel,
    DecisionError,
    Session,
)
from areview.tester.monitor import ScopeMonitor, scope_note

RESULT_FILE = "result.json"
OUTPUT_LOG = "output.log"
# `-P` keeps the flow checkout off the import path.
DIRECTED_DRIVER = (sys.executable, "-P", "-m", "areview.tester.directed_driver")


@dataclass
class Selection:
    flow: FlowSpec
    reasons: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {"flow": self.flow.name, "kind": self.flow.kind, "reasons": self.reasons}


def path_matches(path: str, globs: list[str]) -> str | None:
    for g in globs:
        if fnmatchcase(path, g):
            return g
    return None


def _norm(s: str) -> str:
    return re.sub(r"[-_\s]+", " ", s.lower()).strip()


_TOKEN_STRIP = "`'\",;:()[]<>"


def _suspect_reason(flow: FlowSpec, text: str) -> str | None:
    n = _norm(text)
    if _norm(flow.name) in n:
        return f"suspected behaviour names the flow: {text!r}"
    for t in flow.triggers:
        if _norm(t) and re.search(rf"\b{re.escape(_norm(t))}\b", n):
            return f"suspected behaviour mentions {t!r}: {text!r}"
    for tok in text.split():
        tok = tok.strip(_TOKEN_STRIP)
        tok = re.sub(r":\d+(-\d+)?$", "", tok)  # path:12 or path:12-14
        if ("/" in tok or "." in tok) and (g := path_matches(tok, flow.paths)):
            return f"suspected behaviour names {tok} (matches {g}): {text!r}"
    return None


def select_flows(
    cfg: FlowConfig,
    changed_paths: list[str],
    suspected: list[str],
    picked: Sequence[str] = (),
) -> list[Selection]:
    """Flows to run, in config order. `picked` names flows the model-assisted selector
    asked for; it can only add flows marked `model_selectable`, never remove one."""
    out: list[Selection] = []
    for flow in cfg.flow:
        reasons = []
        for p in changed_paths:
            if g := path_matches(p, flow.paths):
                reasons.append(f"changed path {p} matches {g}")
        for s in suspected:
            if r := _suspect_reason(flow, s):
                reasons.append(r)
        if flow.model_selectable and flow.name in picked:
            reasons.append("picked by the model-assisted selector")
        if reasons:
            out.append(Selection(flow, reasons))
    return out


def unapproved(cfg: FlowConfig, picked: Sequence[str]) -> list[str]:
    """Picks that name no flow approved for model selection; they are not run."""
    allowed = {f.name for f in cfg.flow if f.model_selectable}
    return sorted(set(picked) - allowed)


@dataclass
class FlowRun:
    flow: str
    side: str  # "base" or "head"
    attempt: int
    passed: bool
    returncode: int | None
    timed_out: bool
    duration_s: float
    run_dir: str
    output_log: str
    artifacts: list[str] = field(default_factory=list)  # flow-written files = evidence
    failed_step: str = ""
    violations: list[str] = field(default_factory=list)
    error: str = ""
    directed: bool = False
    steps: list[str] = field(default_factory=list)  # plan steps chosen, in order

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_flow(
    flow: FlowSpec,
    *,
    side: str,
    attempt: int,
    cwd: Path,
    base_url: str,
    run_dir: Path,
    allowed_roots: list[Path],
    passthrough: list[str] | None = None,
    session: Session | None = None,
) -> FlowRun:
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix=f"{run_dir.name}-", dir=run_dir.parent))
    run_dir.chmod(0o755)  # the host worker reads artifacts after the container exits
    artifact_dir = run_dir / "artifacts"
    artifact_dir.mkdir(parents=True)
    output_log = run_dir / OUTPUT_LOG
    skill = str((cwd / flow.skill).resolve()) if flow.skill else ""
    env = child_env(
        {
            "BASE_URL": base_url,
            "ARTIFACT_DIR": str(artifact_dir),
            "AREVIEW_SCOPE": scope_note(base_url),
            "AREVIEW_SKILL": skill,
            "AREVIEW_FLOW": flow.name,
        },
        passthrough,
    )
    port = str(urlsplit(base_url).port or "")
    argv = expand(flow.command, port=port, base_url=base_url, artifact_dir=str(artifact_dir))
    monitor = ScopeMonitor(artifact_dir, allowed_roots=[cwd, *allowed_roots], base_url=base_url)
    channel = Channel(session) if session else None
    if channel and session:
        argv = list(DIRECTED_DRIVER)
        env["AREVIEW_PLAN"] = session.plan.model_dump_json()
        env["AREVIEW_DECIDE_FD"] = str(channel.far.fileno())
    timed_out = False
    error = ""
    rc: int | None = None
    t0 = time.monotonic()
    with output_log.open("wb") as log:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                pass_fds=(channel.far.fileno(),) if channel else (),
            )
        except OSError as e:
            proc = None
            error = f"could not start flow: {e}"
        if proc is not None:
            try:
                if channel:
                    channel.far.close()  # the driver holds it; EOF then means it left
                while proc.poll() is None:
                    if time.monotonic() - t0 > flow.timeout:
                        timed_out = True
                        break
                    if monitor.check():
                        break  # scope violation: kill the run now
                    if channel:
                        channel.serve(0.05)
                    else:
                        time.sleep(0.05)
            except (DecisionError, OSError) as e:
                if session is None:
                    raise
                session.error = str(e)[:500]
            finally:
                kill_group(proc, grace=1.0)
            rc = proc.returncode
    if channel:
        channel.close()
    duration = time.monotonic() - t0
    violations = monitor.finish()

    result = _read_result(artifact_dir / RESULT_FILE)
    if session:
        error = error or _directed_error(session, rc, result, output_log)
        _write_decisions(artifact_dir / DECISIONS_LOG, session)
    passed = (
        not error
        and not timed_out
        and not violations
        and rc == 0
        and result.get("passed", True) is not False
    )
    failed_step = ""
    if not passed:
        failed_step = str(result.get("failed_step") or "") or _last_line(output_log)
        if timed_out:
            failed_step = f"timed out after {flow.timeout:g}s" + (
                f" (last output: {failed_step})" if failed_step else ""
            )
    artifacts = sorted(
        str(p)
        for p in artifact_dir.rglob("*")
        if not p.is_symlink()
        and p.is_file()
        and p.relative_to(artifact_dir).as_posix() != RESULT_FILE
    )
    return FlowRun(
        flow=flow.name,
        side=side,
        attempt=attempt,
        passed=passed,
        returncode=rc,
        timed_out=timed_out,
        duration_s=round(duration, 3),
        run_dir=str(run_dir),
        output_log=str(output_log),
        artifacts=artifacts,
        failed_step=failed_step,
        violations=violations,
        error=error,
        directed=session is not None,
        steps=list(session.done) if session else [],
    )


def _directed_error(session: Session, rc: int | None, result: dict[str, Any], log: Path) -> str:
    """Why a directed attempt proves nothing either way, or "" if it passed or a
    reviewed step failed. The tester's own record of the steps has the last word."""
    if session.error:
        return f"directed run stopped: {session.error}"
    if rc == 0 and session.finished and result.get("passed") is True:
        return ""
    if rc == DRIVER_STEP_FAILED and result.get("passed") is False and session.done:
        return ""
    return f"directed driver did not finish (exit {rc}): {_last_line(log)}"


def _write_decisions(path: Path, session: Session) -> None:
    path.unlink(missing_ok=True)  # never write through something left there
    rows = list(session.trace)
    if session.error:
        rows.append({"stopped": session.error})
    with path.open("x") as fh:
        fh.writelines(json.dumps(row) + "\n" for row in rows)


def _read_result(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _last_line(path: Path) -> str:
    try:
        lines = [ln.strip() for ln in path.read_text(errors="replace").splitlines()]
    except OSError:
        return ""
    lines = [ln for ln in lines if ln]
    return lines[-1][:300] if lines else ""


# --- DAST (Q9) -----------------------------------------------------------------


@dataclass(frozen=True)
class Alert:
    title: str
    risk: str
    url: str

    @property
    def url_path(self) -> str:
        return urlsplit(self.url).path or "/"


def _select(obj: Any, path: str) -> list[Any]:
    """Follow a dotted path, flattening lists at every step ("site.alerts")."""
    items = [obj]
    for key in [k for k in path.split(".") if k]:
        nxt: list[Any] = []
        for it in items:
            for x in it if isinstance(it, list) else [it]:
                if isinstance(x, dict) and key in x:
                    v = x[key]
                    nxt.extend(v if isinstance(v, list) else [v])
        items = nxt
    return [x for it in items for x in (it if isinstance(it, list) else [it])]


def dast_alerts(flow: FlowSpec, run: FlowRun) -> list[Alert]:
    """High-risk alerts from the scanner's JSON report, one per (alert, URL)."""
    path = Path(run.run_dir) / "artifacts" / flow.report
    try:
        report = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    high = {str(h) for h in flow.high_risk}
    out: set[Alert] = set()
    for a in _select(report, flow.alerts):
        if not isinstance(a, dict):
            continue
        risk = str(a.get(flow.risk_field, ""))
        if risk not in high:
            continue
        title = str(a.get(flow.title_field) or "unnamed alert")
        for url in _select(a, flow.url_field):
            if isinstance(url, str):
                out.add(Alert(title, risk, url))
    return sorted(out, key=lambda x: (x.title, x.url))


def dast_files_for(flow: FlowSpec, alert: Alert) -> list[str]:
    """File globs that the alert's URL path maps to."""
    globs: list[str] = []
    for url_glob, file_globs in flow.url_map.items():
        if fnmatchcase(alert.url_path, url_glob):
            globs.extend(file_globs)
    return globs

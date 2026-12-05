"""Base-then-head flow runs and the findings they justify.

For each selected flow:
  base fails                    -> "broken_on_base", no finding (the task is not solvable)
  base passes, head passes      -> "passed"
  head fails, retry passes      -> "flaky", no finding
  head fails twice, no evidence -> "no_artifacts", no finding (D3)
  head fails twice, evidence    -> "regression" and one ExternalFinding (source "tester")
  a scope violation anywhere    -> "scope_violation", no finding, report incomplete (D6)

In directed mode (`areview.tester.directed`) a flow with a reviewed plan is walked step
by step instead: the decider orders the permitted steps on base, and head and its retry
repeat that order. A base app the plan cannot verify, or any decision that cannot be
made, leaves the report incomplete.

Findings never carry a fix: `diff_fix_suggestion` is a note-only diff (D14).
Any crash surfaces as `incomplete`, never as a clean report (D13).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

from areview.agent.review import ExternalFinding
from areview.impact.diff import FileChange
from areview.schema.bugs import Bug, BugCategory, format_line_range
from areview.tester.config import FlowConfig, FlowSpec
from areview.tester.devserver import DevServer, DevServerError, run_install
from areview.tester.directed import Directed, Session
from areview.tester.flows import (
    Alert,
    FlowRun,
    Selection,
    dast_alerts,
    dast_files_for,
    path_matches,
    run_flow,
    select_flows,
    unapproved,
)


@dataclass
class FlowOutcome:
    flow: str
    kind: str
    status: str
    reasons: list[str]
    runs: list[FlowRun] = field(default_factory=list)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "flow": self.flow,
            "kind": self.kind,
            "status": self.status,
            "reasons": self.reasons,
            "detail": self.detail,
            "runs": [r.to_dict() for r in self.runs],
        }


@dataclass
class TesterReport:
    outcomes: list[FlowOutcome] = field(default_factory=list)
    findings: list[ExternalFinding] = field(default_factory=list)
    incomplete: str | None = None  # set when the tester could not finish (D13)
    logs: dict[str, str] = field(default_factory=dict)
    ignored_picks: list[str] = field(default_factory=list)  # not approved on base; not run

    def outcome(self, flow: str) -> FlowOutcome:
        return next(o for o in self.outcomes if o.flow == flow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "incomplete": self.incomplete,
            "outcomes": [o.to_dict() for o in self.outcomes],
            "findings": [finding_to_dict(f) for f in self.findings],
            "logs": self.logs,
            "ignored_picks": self.ignored_picks,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2)


def finding_to_dict(f: ExternalFinding) -> dict[str, Any]:
    return {
        "source": f.source,
        "symbol": f.symbol,
        "evidence": f.evidence,
        "bug": f.bug.model_dump(mode="json"),
    }


class TesterRunner:
    def __init__(self, config: FlowConfig, out_dir: Path, directed: Directed | None = None) -> None:
        self.config = config
        self.out_dir = out_dir
        self.directed = directed

    def run(
        self,
        base_checkout: Path,
        head_checkout: Path,
        changed_paths: Sequence[str | FileChange],
        suspected: Sequence[str] = (),
        *,
        flow_checkout: Path | None = None,
        picked: Sequence[str] = (),
    ) -> TesterReport:
        changes = [_as_change(c) for c in changed_paths]
        paths = [c.display_path for c in changes]
        selections = select_flows(self.config, paths, list(suspected), picked)
        report = TesterReport(
            outcomes=[
                FlowOutcome(s.flow.name, s.flow.kind, "not_run", s.reasons) for s in selections
            ],
            ignored_picks=unapproved(self.config, picked),
        )
        if not selections:
            return report
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self._run(
                report,
                selections,
                base_checkout.resolve(),
                head_checkout.resolve(),
                (flow_checkout or base_checkout).resolve(),
                changes,
                list(suspected),
            )
        except Exception as e:  # noqa: BLE001 - any crash is "incomplete", never clean (D13)
            report.incomplete = f"tester crashed: {type(e).__name__}: {e}"
        if report.incomplete:
            report.findings = []
        return report

    # -- phases ------------------------------------------------------------------

    def _run(
        self,
        report: TesterReport,
        selections: list[Selection],
        base_co: Path,
        head_co: Path,
        flow_co: Path,
        changes: list[FileChange],
        suspected: list[str],
    ) -> None:
        outcomes = {o.flow: o for o in report.outcomes}
        flows = [s.flow for s in selections]
        base_alerts: dict[str, set[tuple[str, str]]] = {}

        # Base: every selected flow must pass here, or the task is not solvable.
        base_error = self._with_server(report, "base", base_co, flows, flow_co, outcomes)
        if base_error:
            report.incomplete = f"base app did not start: {base_error}"
            for o in report.outcomes:
                o.status, o.detail = "broken_on_base", base_error
            return
        head_flows: list[FlowSpec] = []
        for f in flows:
            o = outcomes[f.name]
            if not o.runs:
                continue
            run = o.runs[-1]
            if run.violations:
                o.status, o.detail = "scope_violation", "; ".join(run.violations)
            elif run.error or run.timed_out:
                self._flow_error(report, o, run)
            elif f.kind == "dast":
                if run.error or not (Path(run.run_dir) / "artifacts" / f.report).is_file():
                    o.status = "broken_on_base"
                    o.detail = run.error or f"scanner wrote no report {f.report}"
                else:
                    base_alerts[f.name] = {(a.title, a.url_path) for a in dast_alerts(f, run)}
                    head_flows.append(f)
            elif not run.passed:
                o.status, o.detail = "broken_on_base", run.failed_step or run.error
                if run.directed:
                    report.incomplete = (
                        f"{f.name}: the directed plan did not verify the base app: {o.detail}"
                    )
            else:
                head_flows.append(f)
        self._flag_violations(report)
        if report.incomplete or not head_flows:
            return

        # Head: same flows (scripts still from base), against the app built from head.
        head_error = self._with_server(report, "head", head_co, head_flows, flow_co, outcomes)
        if head_error:
            report.incomplete = f"head app did not start: {head_error}"
            for f in head_flows:
                outcomes[f.name].detail = head_error
            return
        for f in head_flows:
            o = outcomes[f.name]
            if not any(run.side == "head" for run in o.runs):
                continue
            if f.kind == "dast":
                self._judge_dast(report, o, f, base_alerts[f.name], changes)
            else:
                self._judge_flow(report, o, f, changes, suspected)
        self._flag_violations(report)

    def _with_server(
        self,
        report: TesterReport,
        side: str,
        checkout: Path,
        flows: list[FlowSpec],
        flow_cwd: Path,
        outcomes: dict[str, FlowOutcome],
    ) -> str:
        """Install once, then run `flows` against the app built from `checkout`, retrying
        head failures once. Every attempt gets a freshly started server, so state left by
        a failed attempt cannot make the retry fail too. Returns an error string or ""."""
        app = self.config.app
        install_log = self.out_dir / f"install-{side}.log"
        server_log = self.out_dir / f"devserver-{side}.log"
        report.logs[f"devserver-{side}"] = str(server_log)
        try:
            if app.install:
                report.logs[f"install-{side}"] = str(install_log)
                run_install(app, checkout, install_log)
            server_log.unlink(missing_ok=True)
            for f in flows:
                o = outcomes[f.name]
                for attempt in (1, 2):
                    session = self._session(f, side, o)
                    with DevServer(app, checkout, server_log) as srv:
                        run = self._run_one(f, side, attempt, flow_cwd, srv.base_url, session)
                    o.runs.append(run)
                    if run.violations or run.error or run.timed_out:
                        return ""  # nothing after a broken run can be trusted
                    if run.passed or side != "head" or f.kind != "flow":
                        break
        except DevServerError as e:
            return str(e)
        return ""

    def _session(self, f: FlowSpec, side: str, outcome: FlowOutcome) -> Session | None:
        if self.directed is None or f.name not in self.directed.plans:
            return None
        replay = None
        if side == "head":  # the order base ran, from this process's own record
            replay = next(run.steps for run in outcome.runs if run.side == "base")
        return Session(f.name, self.directed.plans[f.name], self.directed.decider, replay)

    def _run_one(
        self,
        f: FlowSpec,
        side: str,
        attempt: int,
        cwd: Path,
        base_url: str,
        session: Session | None,
    ) -> FlowRun:
        suffix = "" if attempt == 1 else f"-retry{attempt - 1}"
        return run_flow(
            f,
            side=side,
            attempt=attempt,
            cwd=cwd,
            base_url=base_url,
            run_dir=self.out_dir / side / f"{_safe(f.name)}{suffix}",
            allowed_roots=[],
            passthrough=self.config.app.env_passthrough,
            session=session,
        )

    def _flag_violations(self, report: TesterReport) -> None:
        bad = [o.flow for o in report.outcomes if o.status == "scope_violation"]
        if bad and not report.incomplete:
            report.incomplete = f"scope violation in {', '.join(bad)}; run stopped (D6)"

    def _flow_error(self, report: TesterReport, outcome: FlowOutcome, run: FlowRun) -> None:
        outcome.status, outcome.detail = "error", run.error or run.failed_step
        report.incomplete = f"{outcome.flow} failed to complete on {run.side}: {outcome.detail}"

    # -- judging -----------------------------------------------------------------

    def _judge_flow(
        self,
        report: TesterReport,
        o: FlowOutcome,
        f: FlowSpec,
        changes: list[FileChange],
        suspected: list[str],
    ) -> None:
        head_runs = [r for r in o.runs if r.side == "head"]
        last = head_runs[-1]
        if any(r.violations for r in head_runs):
            o.status = "scope_violation"
            o.detail = "; ".join(v for r in head_runs for v in r.violations)
            return
        if last.error or last.timed_out:
            self._flow_error(report, o, last)
            return
        if head_runs[0].passed:
            o.status = "passed"
            return
        if last.passed:
            o.status, o.detail = "flaky", f"failed then passed on retry: {head_runs[0].failed_step}"
            return
        evidence = sorted({a for r in head_runs for a in r.artifacts})
        if not evidence:
            o.status = "no_artifacts"
            o.detail = (
                f"failed on head ({last.failed_step or last.error}) but wrote no artifact (D3)"
            )
            return
        anchor = _anchor(changes, f.paths)
        covered = anchor is not None
        if anchor is None:
            # Selected by observed behaviour or the selector, not by a changed path.
            anchor = _observed_anchor(changes, suspected)
        if anchor is None:
            o.status, o.detail = "regression", "no changed file at head to attach the finding to"
            report.incomplete = report.incomplete or (
                f"{f.name} regressed but no changed line can carry the finding"
            )
            return
        o.status = "regression"
        o.detail = last.failed_step
        report.findings.append(_flow_finding(f, last, evidence, anchor, covered))

    def _judge_dast(
        self,
        report: TesterReport,
        o: FlowOutcome,
        f: FlowSpec,
        base_alerts: set[tuple[str, str]],
        changes: list[FileChange],
    ) -> None:
        run = o.runs[-1]
        if run.violations:
            o.status, o.detail = "scope_violation", "; ".join(run.violations)
            return
        report_path = Path(run.run_dir) / "artifacts" / f.report
        if not report_path.is_file():
            o.status, o.detail = "error", run.error or f"scanner wrote no report {f.report}"
            report.incomplete = report.incomplete or f"DAST {f.name} produced no report on head"
            return
        new = [a for a in dast_alerts(f, run) if (a.title, a.url_path) not in base_alerts]
        seen: set[tuple[str, str]] = set()
        for alert in new:
            anchor = _anchor(changes, dast_files_for(f, alert))
            if anchor is None:
                continue  # alert URL is not on a path this PR changed
            key = (alert.title, anchor[0])
            if key in seen:
                continue
            seen.add(key)
            report.findings.append(_dast_finding(f, alert, report_path, anchor))
        o.status = "dast_alerts" if seen else "passed"
        o.detail = f"{len(new)} new high-risk alert(s), {len(seen)} on changed paths"


# -- finding construction ---------------------------------------------------------


def _as_change(c: str | FileChange) -> FileChange:
    return c if isinstance(c, FileChange) else FileChange(path=c, old_path=c)


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name)


def _first_hunk(lines: set[int]) -> tuple[int, int]:
    if not lines:
        return (1, 1)
    ordered = sorted(lines)
    start = end = ordered[0]
    for n in ordered[1:]:
        if n != end + 1:
            break
        end = n
    return (start, end)


def _anchor(changes: list[FileChange], globs: list[str]) -> tuple[str, str] | None:
    """(file, line range) of the first changed file at head matching `globs`."""
    for c in changes:
        if c.path and c.head_lines and path_matches(c.path, globs):
            return c.path, format_line_range(*_first_hunk(c.head_lines))
    return None


def _observed_anchor(changes: list[FileChange], suspected: list[str]) -> tuple[str, str] | None:
    """Where to attach a regression no changed path covers: a changed file that observed
    behaviour names, else the first changed file with lines at head."""
    named = {s.split(":", 1)[0] for s in suspected}
    at_head = [(c.path, c.head_lines) for c in changes if c.path and c.head_lines]
    if not at_head:
        return None
    path, lines = min(at_head, key=lambda item: item[0] not in named)  # stable: first wins
    return path, format_line_range(*_first_hunk(lines))


def _clean(text: str, limit: int = 300) -> str:
    """App/flow output is PR-controlled: strip control chars and fences before quoting."""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", text).replace("`", "'")
    text = " ".join(text.split())
    return text[:limit] + ("..." if len(text) > limit else "")


def _note_diff(lines: list[str]) -> str:
    body = "\n".join("# " + _clean(ln, 200) for ln in lines)
    return f"```diff\n{body}\n```"


def _flow_finding(
    f: FlowSpec, run: FlowRun, evidence: list[str], anchor: tuple[str, str], covered: bool
) -> ExternalFinding:
    file, lines = anchor
    step = _clean(run.failed_step or run.error or f"exit code {run.returncode}")
    listed = "\n".join(f"- `{_clean(a, 1000)}`" for a in evidence)
    if run.directed:
        reproduce = (
            f"walk the reviewed plan `{_clean(f.plan)}` against the app built from head, "
            f"steps in this order: `{_clean(', '.join(run.steps), 600)}`"
        )
    else:
        reproduce = f"start the app from head and run `{_clean(f.command)}` with BASE_URL set to it"
    comment = (
        f"The `{_clean(f.name)}` flow passes on the base branch and fails on this PR's head, "
        f"on the first run and on one retry. Failing step: `{step}`. "
        f"Reproduce: {reproduce}"
        + (f" (verification skill: `{_clean(f.skill)}`)" if f.skill else "")
        + (
            f". The change at `{_clean(file)}:{lines}` is the first changed hunk the flow covers."
            if covered
            else ". No changed line at head falls under this flow's paths. "
            f"`{_clean(file)}:{lines}` is where the finding is attached, not a diagnosis "
            "of the cause."
        )
        + "\n\n"
        f"Artifacts:\n{listed}\n- `{_clean(run.output_log, 1000)}` (flow output)"
    )
    bug = Bug(
        changed_file=file,
        changed_lines=lines,
        bug_category=f.bug_category,
        summary=escape(_clean(f"{f.name} fails on head", 200)).replace("@", "&#64;"),
        comment=comment,
        diff_fix_suggestion=_note_diff(
            [
                "No fix suggested: the tester reports observed behaviour only.",
                f"{f.name} fails at: {step}",
                f"Compare {file}:{lines} with the base branch.",
            ]
        ),
    )
    return ExternalFinding(
        source="tester",
        bug=bug,
        symbol=f"flow:{f.name}",
        evidence="\n".join([*evidence, run.output_log]),
    )


def _dast_finding(
    f: FlowSpec, alert: Alert, report_path: Path, anchor: tuple[str, str]
) -> ExternalFinding:
    file, lines = anchor
    title = _clean(alert.title, 120)
    url = _clean(alert.url, 200)
    bug = Bug(
        changed_file=file,
        changed_lines=lines,
        bug_category=BugCategory.SECURITY,
        summary=f"{title} at {_clean(alert.url_path, 200)} (new on head)",
        comment=(
            f"The `{f.name}` scan reports a high-risk alert ({title}, risk {alert.risk}) at "
            f"{url} on head that is absent on base. That URL maps to {file}, changed in this PR "
            f"at {file}:{lines}. Reproduce: run `{f.command}` against the app started from head.\n\n"
            f"Artifacts:\n- {report_path}"
        ),
        diff_fix_suggestion=_note_diff(
            [
                "No fix suggested: the scanner reports observed behaviour only.",
                f"{title} at {url}",
            ]
        ),
    )
    return ExternalFinding(
        source="tester",
        bug=bug,
        symbol=f"dast:{f.name}:{alert.title}"[:200],
        evidence=str(report_path),
    )

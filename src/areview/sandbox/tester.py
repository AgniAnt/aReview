"""Run functional regressions in a separate container with loopback only."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from areview.agent.flow_select import MAX_OBSERVATIONS, one_line
from areview.agent.review import ExternalFinding
from areview.risk.factors import VerificationEvidence
from areview.sandbox.runner import ContainerRunner, SandboxConfig, _run_dirs
from areview.schema.bugs import Bug, BugCategory

MAX_REPORT_BYTES = 1_000_000
MAX_ARTIFACT_BYTES = 100_000_000
MAX_FINDINGS = 20
MAX_PICKS = 20
TESTER_OUTPUT = PurePosixPath("/out/tester")
FUNCTIONAL_CATEGORIES = {
    BugCategory.AUTH_REGRESSION,
    BugCategory.CHECKOUT_REGRESSION,
    BugCategory.LOGIC_ERROR,
}


@dataclass(frozen=True)
class FunctionalResult:
    findings: tuple[ExternalFinding, ...]
    evidence: VerificationEvidence
    incomplete: str | None = None


class FunctionalTester(Protocol):
    def run(
        self,
        checkout: Path,
        base: str,
        head: str,
        retain: Path,
        *,
        suspected: Sequence[str] = (),
        picked: Sequence[str] = (),
    ) -> FunctionalResult: ...


class FunctionalSandbox:
    def __init__(self, config: SandboxConfig) -> None:
        self.container = ContainerRunner(config)

    def run(
        self,
        checkout: Path,
        base: str,
        head: str,
        retain: Path,
        *,
        suspected: Sequence[str] = (),
        picked: Sequence[str] = (),
    ) -> FunctionalResult:
        """`suspected` and `picked` come from the review sandbox, so they are untrusted.
        The tester only uses them to choose among flows the target branch defines."""
        name = f"areview-tester-{uuid.uuid4().hex[:16]}"
        try:
            with tempfile.TemporaryDirectory(prefix="areview-tester-") as tmp:
                out, inputs = _run_dirs(Path(tmp))
                argv = self.container.container_command(
                    checkout, "deterministic", name, out, inputs, []
                )
                argv += [
                    "areview",
                    "tester",
                    "run",
                    "--repo",
                    "/work",
                    "--base",
                    base,
                    "--head",
                    head,
                    "--out",
                    str(TESTER_OUTPUT),
                    "--shared-output",
                ]
                # `=` keeps a value that starts with "-" from being read as an option.
                argv += [f"--suspected={one_line(s)}" for s in suspected[:MAX_OBSERVATIONS]]
                argv += [f"--model-flow={one_line(p)}" for p in picked[:MAX_PICKS]]
                proc = subprocess.run(
                    argv,
                    env=self.container.cli_env({}),
                    capture_output=True,
                    text=True,
                    timeout=self.container.config.timeout_s,
                    check=False,
                )
                if proc.returncode not in (0, 1) or len(proc.stdout) > MAX_REPORT_BYTES:
                    return _incomplete(
                        f"tester exited {proc.returncode} or exceeded its report limit"
                    )
                report = json.loads(proc.stdout)
                if not isinstance(report, dict):
                    return _incomplete("tester report was not a JSON object")
                if proc.returncode or report.get("incomplete"):
                    return _incomplete(
                        str(report.get("incomplete") or "tester did not finish")[:1000]
                    )
                return _collect(report, out / "tester", retain)
        except subprocess.TimeoutExpired:
            self.container.kill(name)
            return _incomplete("tester timed out")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return _incomplete(f"tester output was unusable: {type(exc).__name__}")


def _record_selection(report: dict[str, Any], outcomes: list[Any], retain: Path) -> None:
    """Keep which flows ran and why, next to the evidence."""
    rows = [{k: o.get(k) for k in ("flow", "status", "reasons", "detail")} for o in outcomes]
    record = {"flows": rows, "ignored_picks": report.get("ignored_picks") or []}
    retain.mkdir(parents=True, exist_ok=True)
    (retain / "tester-flows.json").write_text(json.dumps(record, indent=2) + "\n")


def _incomplete(detail: str) -> FunctionalResult:
    return FunctionalResult((), VerificationEvidence(ran=False, incomplete=True), detail)


def _collect(report: dict[str, Any], output: Path, retain: Path) -> FunctionalResult:
    rows = report["findings"]
    outcomes = report["outcomes"]
    if not isinstance(outcomes, list) or not isinstance(rows, list) or len(rows) > MAX_FINDINGS:
        raise ValueError("invalid functional tester report")
    if any(not isinstance(outcome, dict) for outcome in outcomes):
        raise ValueError("invalid functional tester outcomes")
    _record_selection(report, outcomes, retain)

    findings = []
    copied: set[Path] = set()
    copied_bytes = 0
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("evidence"), str):
            raise ValueError("invalid functional finding")
        bug = Bug.model_validate(row["bug"])
        if row["source"] != "tester" or bug.bug_category not in FUNCTIONAL_CATEGORIES:
            continue
        paths = []
        for line in row["evidence"].splitlines():
            rel = PurePosixPath(line).relative_to(TESTER_OUTPUT)
            source = output.joinpath(*rel.parts)
            expected = output.parent.resolve() / "tester" / rel
            if ".." in rel.parts or source.resolve() != expected or not source.is_file():
                raise ValueError("tester artifact is unavailable")
            if source not in copied:
                copied_bytes += source.stat().st_size
                if copied_bytes > MAX_ARTIFACT_BYTES:
                    raise ValueError("tester artifacts exceed size limit")
                dest = retain / "tester" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, dest)
                copied.add(source)
            paths.append(str(retain / "tester" / rel))
        if paths:
            bug = bug.model_copy(
                update={"comment": bug.comment.replace(str(TESTER_OUTPUT), "tester")}
            )
            findings.append(
                ExternalFinding(
                    source="tester", bug=bug, symbol=str(row["symbol"]), evidence="\n".join(paths)
                )
            )
    passed = sum(outcome.get("status") == "passed" for outcome in outcomes)
    evidence = VerificationEvidence(ran=bool(outcomes), passed=passed, failed=len(findings))
    return FunctionalResult(tuple(findings), evidence)

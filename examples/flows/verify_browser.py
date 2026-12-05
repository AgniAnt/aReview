"""Verify the browser flows on the example app: clean runs and planted regressions.

    uv run --extra browser python examples/flows/verify_browser.py --out runs/browser

Builds a throwaway Git repository from this directory with `flows.browser.toml` as its
flow map, then runs `areview tester run` on:
  - a harmless change, `--clean-runs` times (default 3): both flows must pass each time;
  - one planted functional regression per row of REGRESSIONS: the named flow must
    report it, with a video, screenshots, a trace, and a step log.
Writes summary.json under --out and exits 1 if any expectation is not met.

`--directed` walks the same journeys through their reviewed plans instead, with the
tester asking this process which permitted step to run over its stdio, as the worker
does. The decider here is a stand-in that picks by position, a different way on each
run. No model is used, so this says nothing about how a model would choose.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from areview.impact.git import Repo
from areview.tester.broker import converse
from areview.tester.config import load_flow_config
from areview.tester.directed import Decider, Decision, Plan, load_plans

EXAMPLE = Path(__file__).resolve().parent

# (name, file, original text, replacement, flow, category)
REGRESSIONS = [
    (
        "sign-in rejects the right password",
        "app/auth.py",
        "return hmac.compare_digest(expected, given)",
        "return False",
        "signin-flow",
        "auth-regression",
    ),
    (
        "checkout total is wrong",
        "app/checkout.py",
        '"tea": 450',
        '"tea": 45',
        "checkout-flow",
        "checkout-regression",
    ),
    (
        "checkout button calls a route that does not exist (visible only in the UI)",
        "app/web.py",
        'fetch("/checkout", {method',
        'fetch("/check-out", {method',
        "checkout-flow",
        "checkout-regression",
    ),
]


def git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for role in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{role}_NAME": "fixture", f"GIT_{role}_EMAIL": "fixture@example.invalid"}
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def build_fixture(root: Path) -> str:
    shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(root / "flows.browser.toml", root / ".areview" / "flows.toml")
    git(root, "init", "--quiet", "-b", "main")
    git(root, "add", "-A")
    git(root, "commit", "--quiet", "-m", "base")
    return git(root, "rev-parse", "HEAD")


def change(repo: Path, base: str, path: str, old: str, new: str) -> str:
    git(repo, "checkout", "--quiet", "--detach", base)
    source = (repo / path).read_text()
    if old not in source:
        raise SystemExit(f"fixture drifted: {old!r} is not in {path}")
    (repo / path).write_text(source.replace(old, new, 1))
    git(repo, "commit", "--quiet", "-am", f"change {path}")
    return git(repo, "rev-parse", "HEAD")


class ByPosition:
    """Stand-in for a model: picks the permitted step at a position that depends on the
    run number, so runs walk different orders."""

    def __init__(self, run: int) -> None:
        self.run = run

    def choose(self, plan: Plan, decision: Decision) -> str:
        offset = (0, -1, 1)[self.run % 3]
        return decision.permitted[offset % len(decision.permitted)]


def _unusable(detail: str) -> dict[str, Any]:
    return {"incomplete": detail, "outcomes": [], "findings": []}


def test_app(
    repo: Path, base: str, head: str, out: Path, decider: Decider | None = None
) -> tuple[dict[str, Any], float]:
    started = time.monotonic()
    argv = [sys.executable, "-m", "areview.cli", "tester", "run", "--repo", str(repo)]
    argv += ["--base", base, "--head", head, "--out", str(out)]
    if decider is None:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=900, check=False)
        try:
            report: dict[str, Any] = json.loads(proc.stdout)
        except ValueError:
            report = _unusable(f"exit {proc.returncode}: {proc.stderr[-2000:]}")
        return report, round(time.monotonic() - started, 2)
    config = load_flow_config(Repo(repo), base)
    assert config is not None
    talk = converse(
        [*argv, "--directed", "stdio"],
        # The tester process gets no model setting or key.
        env={k: v for k, v in os.environ.items() if not k.startswith(("AREVIEW_", "OPENAI_"))},
        plans=load_plans(Repo(repo), base, config),
        decider=decider,
        timeout_s=900,
        max_report_bytes=1_000_000,
    )
    report = talk.report or _unusable(talk.error)
    if talk.error:
        report = _unusable(talk.error)
    report["decisions"] = talk.decisions
    return report, round(time.monotonic() - started, 2)


def orders(report: dict[str, Any]) -> dict[str, list[list[str]]]:
    """For each flow, the plan steps of every attempt as "side: steps"."""
    return {
        o["flow"]: [[run["side"], *run["steps"]] for run in o["runs"] if run.get("directed")]
        for o in report["outcomes"]
    }


def artifacts(report: dict[str, Any], flow: str, side: str) -> list[str]:
    return [
        path
        for outcome in report["outcomes"]
        if outcome["flow"] == flow
        for run in outcome["runs"]
        if run["side"] == side
        for path in run["artifacts"]
    ]


def has_evidence(paths: list[str]) -> bool:
    suffixes = {Path(p).suffix for p in paths if Path(p).stat().st_size > 0}
    return {".webm", ".png", ".zip", ".log"} <= suffixes


def verify(
    out: Path, clean_runs: int = 3, decider: Callable[[int], Decider] | None = None
) -> dict[str, Any]:
    """`decider`, given a run number, switches the runs to directed mode."""
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    results: dict[str, Any] = {"clean": [], "regressions": []}
    with tempfile.TemporaryDirectory(prefix="areview-fixture-") as tmp:
        repo = Path(tmp) / "app"
        base = build_fixture(repo)
        head = change(repo, base, "app/server.py", '"""A tiny stdlib app', '"""A small stdlib app')
        for n in range(1, clean_runs + 1):
            chooser = decider(n - 1) if decider else None
            report, seconds = test_app(repo, base, head, out / f"clean-{n}", chooser)
            statuses = {o["flow"]: o["status"] for o in report["outcomes"]}
            ok = (
                report["incomplete"] is None
                and report["findings"] == []
                and statuses == {"signin-flow": "passed", "checkout-flow": "passed"}
                and all(has_evidence(artifacts(report, f, "head")) for f in statuses)
            )
            results["clean"].append(
                {
                    "run": n,
                    "ok": ok,
                    "statuses": statuses,
                    "seconds": seconds,
                    "incomplete": report["incomplete"],
                    "orders": orders(report),
                    "decisions": report.get("decisions", []),
                }
            )
        for n, (name, path, old, new, flow, category) in enumerate(REGRESSIONS, 1):
            head = change(repo, base, path, old, new)
            chooser = decider(n - 1) if decider else None
            report, seconds = test_app(repo, base, head, out / f"regression-{n}", chooser)
            found = [
                (f["symbol"], f["bug"]["bug_category"], f["bug"]["changed_file"])
                for f in report["findings"]
            ]
            evidence = artifacts(report, flow, "head")
            ok = (
                report["incomplete"] is None
                and found == [(f"flow:{flow}", category, path)]
                and has_evidence(evidence)
            )
            results["regressions"].append(
                {
                    "name": name,
                    "ok": ok,
                    "findings": found,
                    "statuses": {o["flow"]: o["status"] for o in report["outcomes"]},
                    "failed_step": next(
                        (o["detail"] for o in report["outcomes"] if o["flow"] == flow), ""
                    ),
                    "head_artifacts": sorted(str(Path(p).relative_to(out)) for p in evidence),
                    "seconds": seconds,
                    "incomplete": report["incomplete"],
                    "orders": orders(report),
                }
            )
    results["ok"] = all(r["ok"] for r in [*results["clean"], *results["regressions"]])
    (out / "summary.json").write_text(json.dumps(results, indent=2) + "\n")
    return results


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", type=Path, default=Path("runs/browser"))
    parser.add_argument("--clean-runs", type=int, default=3)
    parser.add_argument("--directed", action="store_true", help="walk the reviewed plans")
    args = parser.parse_args()
    results = verify(args.out, args.clean_runs, ByPosition if args.directed else None)
    for row in results["clean"]:
        print(
            f"{'PASS' if row['ok'] else 'FAIL'}  clean run {row['run']} ({row['seconds']}s) {row['statuses']}"
        )
    for row in results["regressions"]:
        print(
            f"{'PASS' if row['ok'] else 'FAIL'}  {row['name']} ({row['seconds']}s) -> {row['failed_step']}"
        )
    print(f"artifacts and summary.json in {args.out.resolve()}")
    return 0 if results["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

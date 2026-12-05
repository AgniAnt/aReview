"""`areview tester ...`: run flows base-then-head, or show which flows would run."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tarfile
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from areview.impact.diff import FileChange, parse_diff
from areview.impact.git import GitError, Repo
from areview.tester import prewarm
from areview.tester.config import FLOWS_PATH, load_flow_config
from areview.tester.directed import (
    REPORT_KEY,
    Decider,
    Directed,
    FirstPermitted,
    StdioDecider,
    load_plans,
)
from areview.tester.flows import select_flows, unapproved
from areview.tester.runner import TesterReport, TesterRunner


def _changes(repo: Repo, base: str, head: str) -> list[FileChange]:
    return parse_diff(repo.diff(repo.resolve(base), repo.resolve(head)))


def _export_tree(repo: Repo, sha: str, dest: Path) -> None:
    """Extract committed files without changing the read-only repository."""
    dest.mkdir()
    argv = ["git", "-C", str(repo.path), "archive", "--format=tar", sha]
    with subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as archive:
        assert archive.stdout is not None
        with archive.stdout as stream, tarfile.open(fileobj=stream, mode="r|") as image:
            image.extractall(dest, filter="data")
        if archive.wait():
            raise GitError(f"could not export Git tree {sha}")


def run_tester(
    repo: Path,
    base: str,
    head: str,
    out: Path,
    suspected: Sequence[str] = (),
    picked: Sequence[str] = (),
    decider: Decider | None = None,
) -> TesterReport:
    """Run the base branch's functional flows on a trusted local repository. With a
    `decider`, flows that name a plan are walked step by step in the order it picks."""
    args = argparse.Namespace(
        repo=str(repo),
        head_checkout=None,
        base_checkout=None,
        base=base,
        head=head,
        out=str(out),
        suspected=list(suspected),
        model_flow=list(picked),
        directed="off",
    )
    return _run_report(args, decider)


def _decider(mode: str) -> Decider | None:
    if mode == "first":
        return FirstPermitted()
    if mode == "stdio":
        return StdioDecider(sys.stdin, sys.stdout)
    return None


def _run_report(args: argparse.Namespace, decider: Decider | None = None) -> TesterReport:
    repo = Repo(Path(args.repo or args.head_checkout or "."))
    base, head = repo.resolve(args.base), repo.resolve(args.head)
    cfg = load_flow_config(repo, base)
    if cfg is None:
        return TesterReport()
    cfg = cfg.functional_only()
    changes = parse_diff(repo.diff(base, head))
    suspected = args.suspected or []
    picked = args.model_flow or []
    if not select_flows(cfg, [c.display_path for c in changes], suspected, picked):
        return TesterReport(ignored_picks=unapproved(cfg, picked))
    decider = decider or _decider(args.directed)
    directed = Directed(load_plans(repo, base, cfg), decider) if decider else None
    runner = TesterRunner(cfg, Path(args.out).resolve(), directed)
    if args.base_checkout:
        return runner.run(
            Path(args.base_checkout),
            Path(args.head_checkout),
            changes,
            suspected,
            picked=picked,
        )
    with TemporaryDirectory(prefix="areview-tester-") as scratch:
        root = Path(scratch)
        base_tree, head_tree, flow_tree = root / "base", root / "head", root / "flows"
        _export_tree(repo, base, base_tree)
        _export_tree(repo, head, head_tree)
        _export_tree(repo, base, flow_tree)
        return runner.run(
            base_tree, head_tree, changes, suspected, flow_checkout=flow_tree, picked=picked
        )


def _share_output(out: Path) -> None:
    """Let the worker, which runs as another uid, read and later delete the artifacts.
    The directory sits inside a private host temp dir, so this exposes nothing else."""
    if not out.is_dir():
        return
    for path in (out, *out.rglob("*")):
        if path.is_symlink():
            continue
        with suppress(OSError):
            path.chmod(0o777 if path.is_dir() else path.stat().st_mode | 0o444)


def cmd_run(args: argparse.Namespace) -> int:
    if bool(args.base_checkout) != bool(args.head_checkout):
        print("pass --base-checkout and --head-checkout together", file=sys.stderr)
        return 2
    try:
        report = _run_report(args)
    except (GitError, OSError, ValueError, tarfile.TarError) as e:
        report = TesterReport(incomplete=f"tester setup failed: {e}")
    if args.shared_output:
        _share_output(Path(args.out).resolve())
    if args.directed == "stdio":  # one frame, so it cannot be mistaken for a request
        print(json.dumps({REPORT_KEY: report.to_dict()}), flush=True)
    else:
        print(report.to_json())
    if report.incomplete:
        print(f"tester incomplete: {report.incomplete}", file=sys.stderr)
        return 1
    return 0


def cmd_flows(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = load_flow_config(repo, args.base)
    if cfg is None:
        print(json.dumps({"note": f"no {FLOWS_PATH} on base {args.base}", "flows": []}))
        return 0
    paths = [c.display_path for c in _changes(repo, args.base, args.head)]
    sel = select_flows(cfg.functional_only(), paths, args.suspected or [], args.model_flow or [])
    print(json.dumps({"changed_paths": paths, "flows": [s.to_dict() for s in sel]}, indent=2))
    return 0


def cmd_prewarm(args: argparse.Namespace) -> int:
    mirror = prewarm.Mirror(args.mirror, tuple(args.allow_host or ()))
    if args.inputs:
        if args.repo or args.ref or args.trusted_branch:
            raise ValueError("use --inputs or --repo/--ref/--trusted-branch, not both")
        files = prewarm.inputs_from_dir(Path(args.inputs))
    elif args.repo and args.ref and args.trusted_branch:
        files = prewarm.inputs_from_commit(Repo(Path(args.repo)), args.ref, args.trusted_branch)
    else:
        raise ValueError("give --repo, --ref, and --trusted-branch (or --inputs)")
    prepared = prewarm.plan(files, mirror)
    if args.cache_dir:
        report = {"action": "filled", **prewarm.fill(prepared, mirror, Path(args.cache_dir))}
    elif args.context:
        prewarm.write_context(prepared, mirror, Path(args.context), args.base_image)
        report = {"action": "context", "directory": args.context, **prepared.summary()}
    else:
        report = {"action": "checked", **prepared.summary()}
    print(json.dumps(report, indent=2))
    return 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("tester", help="autonomous tester: run user flows base-then-head")
    sub = p.add_subparsers(dest="tester_cmd", required=True)

    sp = sub.add_parser("run", help="run selected flows on base then head; print the report")
    sp.add_argument("--repo", help="Git repository (default: head checkout or current directory)")
    sp.add_argument("--base-checkout", help="existing base tree for a local trusted run")
    sp.add_argument("--head-checkout", help="existing head tree for a local trusted run")
    sp.add_argument("--base", required=True, help="base ref (the flow map is read from here)")
    sp.add_argument("--head", required=True, help="head ref")
    sp.add_argument(
        "--suspected", action="append", help="suspected behaviour from Analyze bugs (repeatable)"
    )
    sp.add_argument(
        "--model-flow",
        action="append",
        help="flow asked for by the selector; runs only if model_selectable on base (repeatable)",
    )
    sp.add_argument(
        "--directed",
        choices=["off", "first", "stdio"],
        default="off",
        help="walk flows that name a plan step by step: `first` takes the first permitted "
        "step (no model); `stdio` asks the process on stdin/stdout, which holds the model "
        "(used by the sandbox)",
    )
    sp.add_argument("--out", default="tester-out", help="artifact directory")
    sp.add_argument(
        "--shared-output", action="store_true", help="used by the sandbox: let the worker clean up"
    )
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser(
        "prewarm",
        help="fill the package cache from a pinned mirror, from a merged lockfile only",
        description="Check a merged commit's lockfiles against a pinned mirror, then fill a "
        "package cache (--cache-dir) or write a tester image build context (--context). "
        "With neither, only check. This is the one step that uses the network.",
    )
    sp.add_argument("--repo", help="Git repository holding the trusted commit")
    sp.add_argument("--ref", help="commit whose lockfiles to prewarm")
    sp.add_argument("--trusted-branch", help="branch that must already contain --ref")
    sp.add_argument("--inputs", help="directory of manifests and lockfiles (image builds)")
    sp.add_argument("--mirror", required=True, help="package mirror URL (https)")
    sp.add_argument("--allow-host", action="append", help="another host lockfiles may name")
    output = sp.add_mutually_exclusive_group()
    output.add_argument("--cache-dir", help="fill this empty directory")
    output.add_argument("--context", help="write a Docker build context here")
    sp.add_argument("--base-image", default="areview-tester:latest", help="BASE for --context")
    sp.set_defaults(func=cmd_prewarm)

    sp = sub.add_parser("flows", help="list which flows would run and why")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--base", required=True)
    sp.add_argument("--head", required=True)
    sp.add_argument("--suspected", action="append")
    sp.add_argument("--model-flow", action="append")
    sp.set_defaults(func=cmd_flows)

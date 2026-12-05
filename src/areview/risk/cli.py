"""`areview risk ...` subcommands.

    areview risk score --repo PATH --base main --head HEAD [--json] [--evidence F]
    areview risk gate  --repo owner/name --pr N [--checkout PATH] [--store DB]
    areview risk audit --repo owner/name [--pr N] [--store DB]
    areview risk event --repo owner/name --kind revert|incident|merge [--ref X]
    areview risk history --records eval/reverts --repo PATH [--repo PATH] --out DIR

`gate` needs a GitHub token in $GITHUB_TOKEN (or --token-env) with checks:write
and pull_requests:read, and a local clone (--checkout) that has the PR's base
and head commits. It never approves; it publishes the `areview/risk` check.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from areview import config
from areview.impact.git import GitError, Repo
from areview.risk import RiskConfig, audit, breaker
from areview.risk.bands import RiskAssessment, assess
from areview.risk.factors import VerificationEvidence
from areview.store import Store


def _cfg(args: argparse.Namespace) -> RiskConfig:
    return config.section(
        config.load(Path(args.config) if args.config else None), "risk", RiskConfig
    )


def _evidence(args: argparse.Namespace) -> VerificationEvidence | None:
    if not args.evidence:
        return None
    raw = json.loads(Path(args.evidence).read_text())
    return VerificationEvidence(
        ran=bool(raw.get("ran", True)),
        passed=int(raw.get("passed", 0)),
        failed=int(raw.get("failed", 0)),
        incomplete=bool(raw.get("incomplete", False)),
    )


def _print_assessment(a: RiskAssessment) -> None:
    print(f"band {a.band.value}  score {a.score:g}/100  effort {a.effort}  ({a.weights_version})")
    for f in a.factors:
        print(f"  {f.name:<17} {f.score:>5g} x {a.weights[f.name]:g}")
        for r in f.reasons:
            print(f"      - {r}")
    for h in a.hard_blocks:
        print(f"  HARD BLOCK {h.area}")
        for r in h.reasons:
            print(f"      - {r}")
    for n in a.notes:
        print(f"  {n}")


def cmd_score(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    try:
        a = assess(Repo(Path(args.repo)), args.base, args.head, cfg, _evidence(args))
    except GitError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.store:
        audit.record(Store(args.store), args.name or str(Path(args.repo).resolve()), args.pr, a)
    if args.json:
        print(json.dumps(a.to_dict(), indent=2))
    else:
        _print_assessment(a)
    return 0


def cmd_gate(args: argparse.Namespace) -> int:
    from areview.github.client import HttpGitHub
    from areview.risk.gate import StaleAssessment, run_gate

    token = os.environ.get(args.token_env)
    if not token:
        print(f"error: set ${args.token_env} to a GitHub token", file=sys.stderr)
        return 2
    cfg = _cfg(args)
    gh = HttpGitHub(token)
    store = Store(args.store)
    pull = gh.get_pull(args.repo, args.pr)
    base, head = str(pull["base"]["sha"]), str(pull["head"]["sha"])
    trip = breaker.check(args.repo, breaker.StoreCounts(store), cfg)
    try:
        a = assess(Repo(Path(args.checkout)), base, head, cfg, _evidence(args), trip)
        d = run_gate(gh, args.repo, args.pr, a, cfg, store)
    except (GitError, StaleAssessment) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps({k: v for k, v in d.to_dict().items() if k != "summary"}, indent=2))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    print(json.dumps(audit.rows_for(Store(args.store), args.repo, args.pr), indent=2))
    return 0


def cmd_event(args: argparse.Namespace) -> int:
    breaker.StoreCounts(Store(args.store)).record(args.repo, args.kind, args.ref)
    return 0


def cmd_history(args: argparse.Namespace) -> int:
    from areview.evaluation import dataset as ds
    from areview.risk import history

    if args.jobs < 1 or args.controls < 0:
        raise ValueError("--jobs must be positive and --controls nonnegative")
    rows, summary = history.replay(
        ds.load(Path(args.records)),
        [Path(r) for r in args.repo],
        _cfg(args),
        controls_per_revert=args.controls,
        limit=args.limit,
        jobs=args.jobs,
    )
    history.write(Path(args.out), rows, summary)
    print(history.markdown(summary))
    return 1 if summary["hard_block_misses"] else 0


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser("risk", help="risk scoring and approval gating (advisory)")
    sub = p.add_subparsers(dest="risk_cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument(
            "--config", help="areview.toml (default: $AREVIEW_CONFIG or ./areview.toml)"
        )

    sp = sub.add_parser("score", help="score a local change with reasons")
    sp.add_argument("--repo", required=True, help="local git repo path")
    sp.add_argument("--base", required=True)
    sp.add_argument("--head", required=True)
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--evidence", help="JSON {ran, passed, failed, incomplete} from the tester")
    sp.add_argument("--store", help="also write an audit row to this SQLite store")
    sp.add_argument("--name", help="repo name for the audit row (owner/name)")
    sp.add_argument("--pr", type=int)
    common(sp)
    sp.set_defaults(func=cmd_score)

    sp = sub.add_parser("gate", help="publish the areview/risk check for a PR")
    sp.add_argument("--repo", required=True, help="owner/name")
    sp.add_argument("--pr", type=int, required=True)
    sp.add_argument("--checkout", default=".", help="local clone with the PR's commits")
    sp.add_argument("--store", default="areview.db")
    sp.add_argument("--evidence", help="JSON {ran, passed, failed, incomplete} from the tester")
    sp.add_argument("--token-env", default="GITHUB_TOKEN")
    common(sp)
    sp.set_defaults(func=cmd_gate)

    sp = sub.add_parser(
        "history", help="replay scoring over reverted and ordinary commits; exit 1 on a miss"
    )
    sp.add_argument("--records", required=True, help="harvest-reverts output (.jsonl or dir)")
    sp.add_argument("--repo", required=True, action="append", help="local clone; repeatable")
    sp.add_argument("--out", required=True, help="directory for summary.json and history.md")
    sp.add_argument("--controls", type=float, default=1.0, help="control commits per revert")
    sp.add_argument("--limit", type=int, help="at most this many reverts per repository")
    sp.add_argument("--jobs", type=int, default=4)
    common(sp)
    sp.set_defaults(func=cmd_history)

    sp = sub.add_parser("audit", help="print audit rows for a repo or PR")
    sp.add_argument("--repo", required=True, help="owner/name")
    sp.add_argument("--pr", type=int)
    sp.add_argument("--store", default="areview.db")
    sp.set_defaults(func=cmd_audit)

    sp = sub.add_parser("event", help="record a revert, incident, or merge for the breaker")
    sp.add_argument("--repo", required=True, help="owner/name")
    sp.add_argument("--kind", required=True, choices=breaker.EVENT_KINDS)
    sp.add_argument("--ref", default="", help="commit, PR, or incident id")
    sp.add_argument("--store", default="areview.db")
    sp.set_defaults(func=cmd_event)

"""`areview feedback ...` subcommands.

    areview feedback process   --db areview.db --checkouts /srv/repos [--once]
    areview feedback metrics   --db areview.db [--repo o/r] [--weeks 8] [--json]
    areview feedback recurring --db areview.db --repo o/r [--min-prs 3] [--days 90]
    areview feedback filter-check --db areview.db --repo o/r --bugs bugs.json
    areview feedback shadow-sample --db areview.db --repo o/r --count 50 > sample.jsonl
    areview feedback shadow-label  --db areview.db --repo o/r --file sample.jsonl --labeler NAME
    areview feedback shadow-report --db areview.db --repo o/r --bar 0.8
    areview feedback holdout --db areview.db --repo o/r [--split-at 2026-12-01] [--human-only]

`--db` defaults to $AREVIEW_DB. `process` needs GitHub read access: a GitHub
App (AREVIEW_GITHUB_APP_ID + AREVIEW_GITHUB_PRIVATE_KEY_PATH, using each job's
installation) or a token in $GITHUB_TOKEN; and local clones at
<checkouts>/<owner>/<name> that already have the PR's commits fetched.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from areview import config
from areview.feedback import FeedbackConfig, evaluate
from areview.feedback import metrics as metrics_mod
from areview.feedback.embed import make_embedder
from areview.feedback.filter import make_filter
from areview.feedback.processor import FeedbackProcessor
from areview.feedback.recurring import find_groups, proposals_markdown
from areview.github.client import AppAuth, GitHub, HttpGitHub
from areview.impact.git import Repo
from areview.llm.base import LLM
from areview.schema.bugs import Bug
from areview.store import Job, Store

log = logging.getLogger(__name__)


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("feedback", help="feedback loop: outcomes, filter, metrics")
    sub = p.add_subparsers(dest="feedback_cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--db", default=os.environ.get("AREVIEW_DB"), help="store (or $AREVIEW_DB)")
        sp.add_argument("--config", type=Path, help="areview.toml ([feedback] table)")

    sp = sub.add_parser("process", help="worker loop for feedback jobs")
    common(sp)
    sp.add_argument("--checkouts", type=Path, required=True, help="dir with <owner>/<name> clones")
    sp.add_argument("--once", action="store_true", help="process queued jobs, then exit")
    sp.add_argument("--poll", type=float, default=5.0, help="seconds between polls when idle")
    sp.add_argument("--no-model", action="store_true", help="rules only, no cheap-model labeller")
    sp.set_defaults(func=cmd_process)

    sp = sub.add_parser("metrics", help="§9 metrics per repo and ISO week")
    common(sp)
    sp.add_argument("--repo", help="owner/name (default: all repos)")
    sp.add_argument("--weeks", type=int, default=8)
    fmt = sp.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", help="JSON instead of a text table")
    fmt.add_argument("--html", action="store_true", help="standalone HTML dashboard")
    sp.set_defaults(func=cmd_metrics)

    sp = sub.add_parser("recurring", help="propose lint rules / review.md entries (Markdown)")
    common(sp)
    sp.add_argument("--repo", required=True)
    sp.add_argument("--min-prs", type=int, default=3)
    sp.add_argument("--days", type=int, default=90)
    sp.set_defaults(func=cmd_recurring)

    sp = sub.add_parser("shadow-sample", help="export unlabelled findings for a person to label")
    common(sp)
    sp.add_argument("--repo", required=True)
    sp.add_argument("--count", type=int, default=50)
    sp.set_defaults(func=cmd_shadow_sample)

    sp = sub.add_parser("shadow-label", help="import a person's outcome labels")
    common(sp)
    sp.add_argument("--repo", required=True)
    sp.add_argument("--file", type=Path, required=True, help="a filled-in shadow-sample file")
    sp.add_argument("--labeler", required=True, help="name of the person who judged them")
    sp.set_defaults(func=cmd_shadow_label)

    sp = sub.add_parser("shadow-report", help="precision from human labels; exit 1 below the bar")
    common(sp)
    sp.add_argument("--repo", required=True)
    sp.add_argument("--bar", type=float, required=True, help="precision bar the team set (Q15)")
    sp.set_defaults(func=cmd_shadow_report)

    sp = sub.add_parser("holdout", help="measure the comment filter on a later period")
    common(sp)
    sp.add_argument("--repo", required=True)
    sp.add_argument("--history", type=Path, help="labelled findings as JSONL instead of --db")
    sp.add_argument("--split-at", help="ISO date; the holdout starts here (UTC)")
    sp.add_argument("--fraction", type=float, default=0.3, help="latest share held out")
    sp.add_argument("--human-only", action="store_true", help="ignore machine-made labels")
    sp.add_argument("--min-holdout", type=int, default=20)
    sp.set_defaults(func=cmd_holdout)

    sp = sub.add_parser("filter-check", help="dry-run the comment filter on a bugs JSON file")
    common(sp)
    sp.add_argument("--repo", required=True)
    sp.add_argument("--bugs", type=Path, required=True, help='{"bugs": [...]} or a list of bugs')
    sp.set_defaults(func=cmd_filter_check)


def _store(args: argparse.Namespace) -> Store:
    if not args.db:
        raise ValueError("pass --db or set AREVIEW_DB")
    return Store(args.db)


def _cfg(args: argparse.Namespace) -> FeedbackConfig:
    return config.section(config.load(args.config), "feedback", FeedbackConfig)


def cmd_metrics(args: argparse.Namespace) -> int:
    rows = metrics_mod.compute(_store(args), args.repo, args.weeks)
    formatter = (
        metrics_mod.to_json
        if args.json
        else (metrics_mod.to_html if args.html else metrics_mod.to_table)
    )
    print(formatter(rows))
    return 0


def cmd_recurring(args: argparse.Namespace) -> int:
    groups = find_groups(_store(args), args.repo, min_prs=args.min_prs, days=args.days)
    sys.stdout.write(proposals_markdown(args.repo, groups))
    return 0


def cmd_filter_check(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    data = json.loads(args.bugs.read_text())
    raw = data["bugs"] if isinstance(data, dict) else data
    bugs = [Bug.model_validate(b) for b in raw]
    filt = make_filter(_store(args), make_embedder(cfg), replace(cfg, filter_enabled=True))
    out = [
        {
            "summary": d.bug.summary,
            "changed_file": d.bug.changed_file,
            "drop": d.drop,
            "reason": d.reason,
            "rejected": [m.__dict__ for m in d.rejected],
            "fixed": [m.__dict__ for m in d.fixed],
        }
        for d in filt.evaluate(args.repo, bugs)
    ]
    print(json.dumps(out, indent=2))
    return 0


def cmd_shadow_sample(args: argparse.Namespace) -> int:
    for row in evaluate.shadow_sample(_store(args), args.repo, args.count):
        print(json.dumps(row))
    return 0


def cmd_shadow_label(args: argparse.Namespace) -> int:
    n = evaluate.import_labels(_store(args), args.repo, args.file, args.labeler)
    print(json.dumps({"labelled": n, "labeler": args.labeler}))
    return 0


def cmd_shadow_report(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    report = evaluate.shadow_report(_store(args), args.repo, args.bar, cfg.min_labelled)
    print(json.dumps(report, indent=2))
    return 0 if report["meets_bar"] else 1


def cmd_holdout(args: argparse.Namespace) -> int:
    cfg = _cfg(args)
    rows = (
        evaluate.from_jsonl(args.history, args.repo)
        if args.history
        else evaluate.from_store(_store(args), args.repo)
    )
    split_at = None
    if args.split_at:
        when = datetime.fromisoformat(args.split_at)
        split_at = (when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp()
    report = evaluate.holdout(
        rows,
        make_embedder(cfg),
        cfg,
        split_at=split_at,
        fraction=args.fraction,
        human_only=args.human_only,
        min_holdout=args.min_holdout,
    )
    print(json.dumps({"repo": args.repo, **report}, indent=2))
    return 0


def cmd_process(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = _cfg(args)
    llm = None if args.no_model or not cfg.use_model_labeller else _cheap_llm()
    proc = FeedbackProcessor(
        _store(args),
        _github_factory(),
        lambda job: _checkout(args.checkouts, job),
        llm=llm,
        embedder=make_embedder(cfg),
        cfg=cfg,
    )
    while True:
        report = proc.run_once()
        if report is not None:
            log.info(
                "job %s: %d addressed, %d labelled",
                report.job_id,
                sum(a.addressed for a in report.addressed),
                sum(lb.outcome is not None for lb in report.labels),
            )
            continue
        if args.once:
            return 0
        time.sleep(args.poll)


def _checkout(root: Path, job: Job) -> Repo:
    path = root / job.repo
    if not (path / ".git").exists() and not (path / "HEAD").exists():
        raise FileNotFoundError(f"no clone of {job.repo} at {path}")
    return Repo(path)


def _cheap_llm() -> LLM | None:
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM

    env = os.environ
    cheap = env.get("AREVIEW_CHEAP_MODEL")
    if not cheap:
        log.warning("AREVIEW_CHEAP_MODEL unset: outcome labelling uses rules only")
        return None
    # Only the cheap tier is used here; the frontier model is not needed.
    cfg = LLMConfig.from_env(frontier_model=env.get("AREVIEW_FRONTIER_MODEL") or cheap)
    return OpenAICompatLLM(cfg)


def _github_factory() -> Any:
    env = os.environ
    app_id = env.get("AREVIEW_GITHUB_APP_ID")
    key_path = env.get("AREVIEW_GITHUB_PRIVATE_KEY_PATH")
    if app_id and key_path:
        auth = AppAuth(app_id, Path(key_path).read_text())

        def for_job(job: Job) -> GitHub:
            if job.installation_id is None:
                raise ValueError(f"job {job.id} has no installation_id")
            return HttpGitHub(auth.installation_token(job.installation_id))

        return for_job
    token = env.get("GITHUB_TOKEN")
    if not token:
        raise ValueError(
            "set AREVIEW_GITHUB_APP_ID + AREVIEW_GITHUB_PRIVATE_KEY_PATH or GITHUB_TOKEN"
        )
    client = HttpGitHub(token)
    return lambda job: client

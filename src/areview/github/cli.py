"""`areview github ...`: webhook server, review worker, local dry run.

    areview github serve       [--host 0.0.0.0] [--port 8080]
    areview github worker      [--once] [--poll 2]
    areview github post-local  --repo . --base main --head HEAD [--mode deterministic]

Configuration comes from the `[github]` table of areview.toml (secrets via
`*_env` keys naming environment variables):

    [github]
    app_id = "123456"
    private_key_path = "/run/secrets/areview-app.pem"
    webhook_secret_env = "AREVIEW_WEBHOOK_SECRET"
    db_path = "var/areview.db"
    cache_dir = "var/cache"
    shadow = true
    mode = "agent"          # or "deterministic"
    # GitHub Enterprise Server (https only; http is accepted for loopback test doubles)
    # api_url = "https://github.example.com/api/v3"
    # clone_url = "https://github.example.com/{repo}.git"
    # directed_flows = true   # needs tester_image; see areview.tester.directed
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx

from areview import config
from areview.agent.profiles import resolve as resolve_profiles
from areview.github.client import API, AppAuth, GitHub, HttpGitHub, require_secure_url
from areview.github.poster import Poster, commentable_ranges, plan_comments, render_body
from areview.github.worker import FLOW_SELECTION
from areview.impact.git import Repo
from areview.llm.base import LLM
from areview.runner import InProcessRunner, RunRequest
from areview.schema.result import Complete
from areview.store import Store
from areview.tester.directed import Decider

EXIT_INCOMPLETE = 3
DECISION_TOKEN_CAP = 100_000  # per tester run


@dataclass
class GitHubConfig:
    app_id: str = ""
    private_key_path: str = ""
    webhook_secret: str | None = None  # from webhook_secret_env
    db_path: str = "var/areview.db"
    cache_dir: str = "var/cache"
    shadow: bool = True
    mode: str = "agent"
    profiles: list[str] = field(default_factory=list)  # specialised review passes (Q14)
    bot_login: str = "areview[bot]"
    check_name: str = "areview"
    artifacts_dir: str | None = None
    tester_image: str | None = None
    flow_selection: str = "paths"  # "paths" | "analysis" | "model"; see github.worker
    # Model-directed decision points for flows whose base branch names a plan. The
    # worker holds the model; the tester container stays offline. Off by default.
    directed_flows: bool = False
    api_url: str = API
    clone_url: str = "https://github.com/{repo}.git"


def load_config(path: str | None) -> GitHubConfig:
    cfg = config.load(Path(path) if path else None)
    gh = config.section(cfg, "github", GitHubConfig)
    if gh.mode not in ("agent", "deterministic"):
        raise ValueError(f"[github] mode must be agent or deterministic, not {gh.mode!r}")
    if resolve_profiles(gh.profiles) and gh.mode != "agent":
        raise ValueError('[github] profiles need mode = "agent"')
    if gh.flow_selection not in FLOW_SELECTION:
        raise ValueError(f"[github] flow_selection must be one of {FLOW_SELECTION}")
    if gh.flow_selection != "paths" and not gh.tester_image:
        raise ValueError(f"[github] flow_selection {gh.flow_selection!r} needs a tester_image")
    if gh.flow_selection == "model" and gh.mode != "agent":
        raise ValueError('[github] flow_selection "model" needs mode = "agent"')
    if gh.directed_flows and not (gh.tester_image and gh.mode == "agent"):
        raise ValueError('[github] directed_flows needs a tester_image and mode = "agent"')
    gh.api_url = require_secure_url(gh.api_url, "[github] api_url")
    if "{repo}" not in gh.clone_url:
        raise ValueError("[github] clone_url must contain {repo}")
    if "://" in gh.clone_url and not gh.clone_url.startswith("file://"):
        require_secure_url(gh.clone_url, "[github] clone_url")
    return gh


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("github", help="GitHub App: webhook server, worker, poster")
    p.add_argument(
        "--config", help="path to areview.toml (default: $AREVIEW_CONFIG or ./areview.toml)"
    )
    sub = p.add_subparsers(dest="gcmd", required=True)

    sp = sub.add_parser("serve", help="run the webhook receiver")
    sp.add_argument("--host", default="0.0.0.0")
    sp.add_argument("--port", type=int, default=8080)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("worker", help="claim and run review jobs")
    sp.add_argument("--once", action="store_true", help="process at most one job, then exit")
    sp.add_argument("--poll", type=float, default=2.0, help="seconds between polls when idle")
    sp.set_defaults(func=cmd_worker)

    sp = sub.add_parser("post-local", help="review a local repo and print what would be posted")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--base", required=True)
    sp.add_argument("--head", required=True)
    sp.add_argument("--mode", choices=["agent", "deterministic"], default="deterministic")
    sp.add_argument("--pr-description", help="file with the PR description (untrusted)")
    sp.set_defaults(func=cmd_post_local)


def _flow_decider() -> Decider:
    """A fresh client per tester run, so each has its own small token cap."""
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM
    from areview.tester.directed import LlmDecider

    settings = LLMConfig.from_env(max_total_tokens=DECISION_TOKEN_CAP, timeout_s=60.0)
    return LlmDecider(OpenAICompatLLM(settings))


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from areview.github.server import create_app

    gh = load_config(args.config)
    if not gh.webhook_secret:
        print(
            "error: [github] webhook_secret_env must name a set environment variable",
            file=sys.stderr,
        )
        return 2
    app = create_app(Store(gh.db_path), gh.webhook_secret, bot_login=gh.bot_login)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    from areview.feedback import FeedbackConfig
    from areview.feedback.cli import _cheap_llm
    from areview.feedback.embed import make_embedder
    from areview.feedback.filter import make_filter
    from areview.feedback.processor import FeedbackProcessor, JobReport
    from areview.github.checkout import GitCheckout, job_checkout
    from areview.github.worker import JobOutcome, Worker
    from areview.risk import RiskConfig
    from areview.sandbox.cli import make_runner
    from areview.sandbox.runner import SandboxConfig
    from areview.sandbox.tester import FunctionalSandbox
    from areview.wiki import load_wiki_config
    from areview.wiki.cli import make_purpose_llm
    from areview.wiki.refresh import RefreshResult, WikiRefreshProcessor

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    gh = load_config(args.config)
    if not gh.app_id or not gh.private_key_path:
        print("error: [github] app_id and private_key_path are required", file=sys.stderr)
        return 2
    if gh.tester_image and not gh.artifacts_dir:
        print("error: [github] tester_image requires a private artifacts_dir", file=sys.stderr)
        return 2
    raw = config.load(Path(args.config) if args.config else None)
    sb = config.section(raw, "sandbox", SandboxConfig)
    if gh.mode == "agent" and (not sb.proxy_admin_secret or not sb.preflight):
        print(
            "error: agent worker needs [sandbox] proxy_admin_secret_env and preflight",
            file=sys.stderr,
        )
        return 2
    feedback_cfg = config.section(raw, "feedback", FeedbackConfig)
    risk_cfg = config.section(raw, "risk", RiskConfig)
    wiki_cfg = load_wiki_config(raw)
    if gh.bot_login not in risk_cfg.app_logins:
        risk_cfg.app_logins.append(gh.bot_login)
    decider = _flow_decider if gh.directed_flows else None
    if decider is not None:
        try:
            decider()
        except Exception as e:  # noqa: BLE001 - missing model settings, bad prices
            print(f"error: [github] directed_flows needs a model: {e}", file=sys.stderr)
            return 2
    auth = AppAuth(
        gh.app_id,
        Path(gh.private_key_path).read_text(),
        http=httpx.Client(base_url=gh.api_url, timeout=30),
        read_issues=wiki_cfg.tickets,
    )

    def github_for(installation_id: int | None) -> GitHub:
        if installation_id is None:
            raise ValueError("job has no installation id")
        return HttpGitHub(auth.installation_token(installation_id), http=auth.http)

    store = Store(gh.db_path)
    checkout = GitCheckout(
        Path(gh.cache_dir),
        token_for=lambda iid: auth.installation_token(iid, contents_only=True),
        remote_url=gh.clone_url,
    )
    embedder = make_embedder(feedback_cfg)
    filters = [make_filter(store, embedder, feedback_cfg)] if feedback_cfg.filter_enabled else []
    worker = Worker(
        store,
        github_for,
        checkout,
        make_runner(sb),
        lambda client: Poster(
            client, store, shadow=gh.shadow, check_name=gh.check_name, filters=filters
        ),
        mode=gh.mode,
        profiles=tuple(gh.profiles),
        flow_selection=gh.flow_selection,
        risk=risk_cfg,
        wiki=wiki_cfg,
        tester=FunctionalSandbox(replace(sb, image=gh.tester_image), decider)
        if gh.tester_image
        else None,
        artifacts_dir=Path(gh.artifacts_dir) if gh.artifacts_dir else None,
    )
    host_key = os.environ.get("AREVIEW_API_KEY") or os.environ.get("OPENAI_API_KEY")
    feedback = FeedbackProcessor(
        store,
        lambda job: github_for(job.installation_id),
        lambda job: job_checkout(checkout, job),
        cfg=feedback_cfg,
        llm=_cheap_llm() if feedback_cfg.use_model_labeller and host_key else None,
        embedder=embedder,
        refresh_refs=True,
    )
    wiki = (
        WikiRefreshProcessor(
            store,
            lambda job: job_checkout(checkout, job),
            llm=make_purpose_llm(wiki_cfg),
            config=wiki_cfg.crawl,
        )
        if wiki_cfg.enabled
        else None
    )
    processors: list[Callable[[], JobOutcome | JobReport | RefreshResult | None]] = [
        worker.run_once,
        feedback.run_once,
    ]
    if wiki is not None:
        processors.append(wiki.run_once)
    if args.once:
        for process in processors:
            outcome = process()
            if outcome is not None:
                print(json.dumps(asdict(outcome)))
                job = store.job(outcome.job_id)
                if (job is not None and job.status == "failed") or (
                    isinstance(outcome, JobOutcome) and outcome.status == "incomplete"
                ):
                    return EXIT_INCOMPLETE
                return 0
        print(json.dumps({"status": "idle"}))
        return 0
    while True:
        results = [process() for process in processors]
        if all(result is None for result in results):
            time.sleep(args.poll)


def cmd_post_local(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    base, head = repo.resolve(args.base), repo.resolve(args.head)
    desc = Path(args.pr_description).read_text() if args.pr_description else ""
    runner = InProcessRunner(make_llm=_make_llm)
    run = runner.run(RunRequest(repo.path, base, head, mode=args.mode, pr_description=desc))
    if not isinstance(run.result, Complete):
        print(f"review incomplete: {run.result.reason.value}")
        if run.result.detail:
            print(run.result.detail)
        return EXIT_INCOMPLETE
    plan = plan_comments(run.result.report.bugs, commentable_ranges(repo.path, base, head))
    if not plan.inline and not plan.in_body:
        print("No bugs found; nothing would be posted.")
        return 0
    print("=== review body ===")
    print(render_body(plan, 1))
    for _, rc in plan.inline:
        where = f"{rc.path}:{rc.start_line}-{rc.line}" if rc.start_line else f"{rc.path}:{rc.line}"
        print(f"\n=== inline comment at {where} ===")
        print(rc.body)
    return 0


def _make_llm() -> LLM:
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM

    return OpenAICompatLLM(LLMConfig.from_env())

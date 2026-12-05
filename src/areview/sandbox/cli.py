"""`areview sandbox ...` commands.

    areview sandbox proxy      serve the model proxy (needs AREVIEW_UPSTREAM_BASE_URL,
                               AREVIEW_UPSTREAM_API_KEY, AREVIEW_PROXY_ADMIN_SECRET)
    areview sandbox preflight  check the review network's egress; exit 1 on failure
    areview sandbox run        one sandboxed review of --base..--head; exit 0/3 like `review`

Configuration: the `[sandbox]` table of areview.toml (see docker/README.md).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import Any

from areview import config as cfgmod
from areview.runner import ReviewRunner
from areview.sandbox.runner import SandboxConfig

EXIT_INCOMPLETE = 3


def load_config(path: str | None) -> SandboxConfig:
    return cfgmod.section(cfgmod.load(Path(path) if path else None), "sandbox", SandboxConfig)


def cmd_proxy(args: argparse.Namespace) -> int:
    import uvicorn

    from areview.sandbox.proxy import DEFAULT_ALLOWED, TokenRegistry, create_admin_app, create_app

    upstream = os.environ.get("AREVIEW_UPSTREAM_BASE_URL", "")
    key = os.environ.get("AREVIEW_UPSTREAM_API_KEY", "")
    secret = os.environ.get("AREVIEW_PROXY_ADMIN_SECRET", "")
    missing = [
        n
        for n, v in (
            ("AREVIEW_UPSTREAM_BASE_URL", upstream),
            ("AREVIEW_UPSTREAM_API_KEY", key),
            ("AREVIEW_PROXY_ADMIN_SECRET", secret),
        )
        if not v
    ]
    if missing:
        print(f"error: set {', '.join(missing)}", file=sys.stderr)
        return 2
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    registry = TokenRegistry()
    app = create_app(registry, upstream, key, allowed=args.allow or DEFAULT_ALLOWED)
    admin = create_admin_app(registry, secret)
    servers = [
        uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="info")),
        uvicorn.Server(
            uvicorn.Config(admin, host=args.admin_host, port=args.admin_port, log_level="info")
        ),
    ]

    async def serve() -> None:
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(serve())
    return 0


def cmd_preflight(args: argparse.Namespace) -> int:
    from areview.sandbox.egress import preflight

    result = preflight(load_config(args.config))
    print(result.to_json())
    return 0 if result.ok else 1


def make_runner(sb: SandboxConfig, local: bool = False) -> ReviewRunner:
    from areview.sandbox.runner import ContainerRunner, HttpTokenIssuer, LocalRunner

    if local:
        return LocalRunner(timeout_s=sb.timeout_s, max_tokens=sb.max_tokens)
    issuer = (
        HttpTokenIssuer(sb.proxy_admin_url, sb.proxy_admin_secret)
        if sb.proxy_admin_secret
        else None
    )
    return ContainerRunner(sb, issuer)


def cmd_run(args: argparse.Namespace) -> int:
    from areview.impact.git import Repo
    from areview.runner import RunRequest
    from areview.schema.result import Complete

    repo = Repo(Path(args.repo))
    req = RunRequest(
        checkout=Path(args.repo).resolve(),
        base=repo.resolve(args.base),
        head=repo.resolve(args.head),
        mode=args.mode,
        pr_description=Path(args.pr_description).read_text() if args.pr_description else "",
        max_findings=args.max_findings,
    )
    run = make_runner(load_config(args.config), args.local).run(req)
    print(run.result.to_json())
    return 0 if isinstance(run.result, Complete) else EXIT_INCOMPLETE


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("sandbox", help="sandboxed review runner and model proxy")
    sub = p.add_subparsers(dest="sandbox_cmd", required=True)

    sp = sub.add_parser("proxy", help="serve the model proxy and its admin listener")
    sp.add_argument("--host", default="0.0.0.0", help="model API listener (review network)")
    sp.add_argument("--port", type=int, default=8780)
    sp.add_argument("--admin-host", default="127.0.0.1", help="token admin listener (worker)")
    sp.add_argument("--admin-port", type=int, default=8781)
    sp.add_argument(
        "--allow",
        action="append",
        help="allowed 'METHOD /path' (repeatable; default chat completions and embeddings)",
    )
    sp.set_defaults(func=cmd_proxy)

    sp = sub.add_parser("preflight", help="verify the review network reaches only the proxy")
    sp.add_argument("--config", help="areview.toml (default: $AREVIEW_CONFIG or ./areview.toml)")
    sp.set_defaults(func=cmd_preflight)

    sp = sub.add_parser("run", help="run one sandboxed review and print the result")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--base", required=True)
    sp.add_argument("--head", required=True)
    sp.add_argument("--mode", choices=["deterministic", "agent"], default="deterministic")
    sp.add_argument("--pr-description", help="file containing the PR description (untrusted)")
    sp.add_argument("--max-findings", type=int, default=10)
    sp.add_argument("--local", action="store_true", help="host subprocess, no isolation (dev)")
    sp.add_argument("--config", help="areview.toml (default: $AREVIEW_CONFIG or ./areview.toml)")
    sp.set_defaults(func=cmd_run)

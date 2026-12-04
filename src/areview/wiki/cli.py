"""Commands for building and using the living wiki."""

from __future__ import annotations

import argparse
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import openai

from areview import config
from areview.evaluation.dataset import SPLITS, load
from areview.evaluation.labels import load_labels
from areview.impact.git import Repo
from areview.llm.base import LLM
from areview.store import Job, Store
from areview.wiki import WikiConfig, load_wiki_config
from areview.wiki import batch as wiki_batch
from areview.wiki.crawl import Crawler
from areview.wiki.incidents import ingest, load_incidents
from areview.wiki.mcp_client import MCPContext
from areview.wiki.refresh import KIND, WikiRefreshProcessor
from areview.wiki.store import WikiStore
from areview.wiki.tools import gotchas_for

log = logging.getLogger(__name__)


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = subparsers.add_parser("wiki", help="living wiki and read-only context sources")
    p.add_argument("--config", type=Path, help="path to areview.toml")
    p.add_argument("--db", type=Path, help="shared aReview SQLite database (or $AREVIEW_DB)")
    sub = p.add_subparsers(dest="wiki_cmd", required=True)

    sp = sub.add_parser("crawl", help="full crawl at a local checkout ref")
    sp.add_argument("--repo", type=Path, required=True)
    sp.add_argument("--name", help="wiki repository key (default: checkout directory name)")
    sp.add_argument("--ref", default="HEAD")
    sp.set_defaults(func=cmd_crawl)

    sp = sub.add_parser("enqueue-crawl", help="schedule a full crawl at a local checkout ref")
    sp.add_argument("--repo", type=Path, required=True)
    sp.add_argument("--name", required=True, help="wiki repository key (owner/name)")
    sp.add_argument("--ref", default="HEAD")
    sp.add_argument("--installation-id", type=int, help="GitHub App installation for the worker")
    sp.set_defaults(func=cmd_enqueue_crawl)

    sp = sub.add_parser(
        "batch-submit", help="send an indexed commit's fallback purposes to OpenAI Batch"
    )
    sp.add_argument("--repo", type=Path, required=True)
    sp.add_argument("--name", required=True, help="wiki repository key")
    sp.add_argument("--ref", default="HEAD")
    sp.add_argument("--model", help="OpenAI Batch model (default: $AREVIEW_CHEAP_MODEL)")
    sp.set_defaults(func=cmd_batch_submit)

    sp = sub.add_parser(
        "batch-apply", help="apply completed purpose summaries to matching wiki entries"
    )
    sp.add_argument("--id", required=True, help="batch ID from batch-submit")
    sp.set_defaults(func=cmd_batch_apply)

    sp = sub.add_parser("process", help="process default-branch wiki jobs using local clones")
    sp.add_argument(
        "--checkouts", type=Path, required=True, help="directory with owner/name clones"
    )
    sp.add_argument("--once", action="store_true", help="process at most one job, then exit")
    sp.add_argument("--poll", type=float, default=5.0)
    sp.set_defaults(func=cmd_process)

    sp = sub.add_parser("ingest", help="import confirmed revert/fix labels or incident JSONL")
    sp.add_argument("--name", help="wiki repository key")
    sp.add_argument("--records", type=Path)
    sp.add_argument("--labels", type=Path)
    sp.add_argument("--split", choices=SPLITS, help="limit dataset record ingestion to one split")
    sp.add_argument("--incidents", type=Path)
    sp.set_defaults(func=cmd_ingest)

    sp = sub.add_parser("gotchas", help="render stored history as review.md sections")
    sp.add_argument("--name", required=True, help="wiki repository key")
    sp.add_argument("paths", nargs="+", help="repository-relative paths")
    sp.set_defaults(func=cmd_gotchas)

    sp = sub.add_parser("mcp-tools", help="list allow-listed read-only MCP context tools")
    sp.set_defaults(func=cmd_mcp_tools)


def _db(args: argparse.Namespace, raw: dict[str, Any]) -> Store:
    db = args.db or os.environ.get("AREVIEW_DB") or raw.get("github", {}).get("db_path")
    return Store(db or "var/areview.db")


def make_purpose_llm(cfg: WikiConfig) -> LLM | None:
    if not cfg.use_model:
        return None
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM

    cheap = os.environ.get("AREVIEW_CHEAP_MODEL")
    return OpenAICompatLLM(LLMConfig.from_env(frontier_model=cheap))


def cmd_crawl(args: argparse.Namespace) -> int:
    raw = config.load(args.config)
    cfg = load_wiki_config(raw)
    wiki = WikiStore(_db(args, raw))
    crawler = Crawler(wiki, make_purpose_llm(cfg), cfg.crawl)
    name = args.name or args.repo.resolve().name
    stats = crawler.crawl(Repo(args.repo), name, args.ref)
    print(json.dumps(stats.to_dict(), indent=2))
    return 0


def cmd_process(args: argparse.Namespace) -> int:
    if args.poll <= 0:
        raise ValueError("--poll must be positive")
    raw = config.load(args.config)
    cfg = load_wiki_config(raw)
    root = args.checkouts.resolve()

    @contextmanager
    def checkout(job: Job) -> Iterator[Repo]:
        repo = (root / job.repo).resolve()
        if not repo.is_relative_to(root) or not (
            (repo / ".git").exists() or (repo / "HEAD").exists()
        ):
            raise ValueError(f"no checkout for {job.repo} under {root}")
        yield Repo(repo)

    processor = WikiRefreshProcessor(
        _db(args, raw), checkout, llm=make_purpose_llm(cfg), config=cfg.crawl
    )
    logging.basicConfig(level=logging.INFO)
    while True:
        result = processor.run_once()
        if args.once:
            print(json.dumps({"status": "idle"} if result is None else vars(result), default=vars))
            return 1 if result is not None and result.status == "failed" else 0
        if result is None:
            time.sleep(args.poll)
        else:
            log.info("wiki refresh job %s: %s", result.job_id, result.status)


def cmd_enqueue_crawl(args: argparse.Namespace) -> int:
    sha = Repo(args.repo).resolve(args.ref)
    store = _db(args, config.load(args.config))
    job_id = store.enqueue(
        args.name,
        0,
        sha,
        sha,
        installation_id=args.installation_id,
        kind=KIND,
        payload={"full": True},
    )
    print(json.dumps({"job_id": job_id, "head": sha}))
    return 0


def _batch_client() -> openai.OpenAI:
    return openai.OpenAI(
        base_url=os.environ.get("AREVIEW_BASE_URL"),
        api_key=os.environ.get("AREVIEW_API_KEY"),
        max_retries=0,
    )


def cmd_batch_submit(args: argparse.Namespace) -> int:
    model = args.model or os.environ.get("AREVIEW_CHEAP_MODEL")
    if not model:
        raise ValueError("pass --model or set AREVIEW_CHEAP_MODEL")
    raw = config.load(args.config)
    cfg = load_wiki_config(raw)
    wiki = WikiStore(_db(args, raw))
    try:
        with _batch_client() as client:
            result = wiki_batch.submit(
                wiki, client, Repo(args.repo), args.name, args.ref, model, cfg.crawl
            )
    except openai.OpenAIError as e:
        raise ValueError(f"could not submit OpenAI wiki batch ({type(e).__name__})") from e
    print(json.dumps(asdict(result)))
    return 0


def cmd_batch_apply(args: argparse.Namespace) -> int:
    wiki = WikiStore(_db(args, config.load(args.config)))
    try:
        with _batch_client() as client:
            result = wiki_batch.apply(wiki, client, args.id)
    except openai.OpenAIError as e:
        raise ValueError(f"could not fetch OpenAI wiki batch ({type(e).__name__})") from e
    print(json.dumps(asdict(result)))
    return 1 if result.status in ("failed", "expired", "cancelled") else 0


def cmd_ingest(args: argparse.Namespace) -> int:
    if bool(args.records) != bool(args.labels) or not (args.records or args.incidents):
        raise ValueError("pass --records and --labels together, --incidents, or both")
    if args.labels and not args.labels.exists():
        raise ValueError(f"labels path does not exist: {args.labels}")
    records = load(args.records) if args.records else []
    if args.split:
        records = [record for record in records if record.split == args.split]
    incidents = load_incidents(args.incidents) if args.incidents else []
    if any(not (incident.repo or args.name) for incident in incidents):
        raise ValueError("pass --name or supply repo on each incident")
    report = ingest(
        WikiStore(_db(args, config.load(args.config))),
        records=records,
        labels=load_labels(args.labels) if args.labels else None,
        incidents=incidents,
        name=args.name,
    )
    print(json.dumps(report.to_dict(), indent=2))
    return 0


def cmd_gotchas(args: argparse.Namespace) -> int:
    wiki = WikiStore(_db(args, config.load(args.config)))
    gotchas = gotchas_for(wiki, args.name, args.paths)
    if gotchas:
        print(gotchas)
    return 0


def cmd_mcp_tools(args: argparse.Namespace) -> int:
    context = MCPContext(load_wiki_config(config.load(args.config)).mcp)
    tools = [{"name": spec.name, "parameters": spec.parameters} for spec in context.tools()]
    print(json.dumps({"tools": tools, "problems": context.problems}, indent=2))
    return 1 if context.problems else 0

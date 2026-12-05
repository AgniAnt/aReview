"""`areview experiments ...` subcommands (plan §11).

areview experiments compare   --dataset D --variant a.toml --variant b.toml --runs 3
areview experiments sweep     --dataset D --variant base.toml [--state S] [--force]
areview experiments inversion --repo PATH --rev REF [--base REF] [--branch NAME]
areview experiments nightly   --repo owner/name --store DB --checkout PATH [--dry-run]
areview experiments prepare-wiki --dataset D --wiki-db W.db --out D2.jsonl [--labels L]
areview experiments refusal-smoke --variant agent.toml
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from areview.evaluation import dataset as ds
from areview.experiments import compare as cmp
from areview.experiments import inversion, nightly, variants
from areview.experiments import sweep as sw
from areview.impact.git import Repo
from areview.llm.base import ToolSpec


def _reviewers(
    configured: Sequence[variants.Variant], wiki_db: str | None
) -> Callable[[variants.Variant], cmp.Reviewer]:
    context = None
    if any(v.wiki for v in configured):
        if not wiki_db or not Path(wiki_db).is_file():
            raise ValueError("wiki variants need --wiki-db pointing to an existing wiki snapshot")

        from areview.store import Store
        from areview.wiki.store import WikiStore
        from areview.wiki.tools import WikiTools

        wiki = WikiStore(Store(wiki_db))

        def context_tools(v: variants.Variant, record: ds.DatasetRecord) -> list[ToolSpec]:
            if not v.wiki:
                return []
            key = str(record.meta.get("wiki_key") or Path(record.repo).name)
            return WikiTools(wiki, key).specs()

        context = context_tools

    return lambda v: variants.reviewer_for(v, variants.live_llm_factory, context)


def cmd_compare(args: argparse.Namespace) -> int:
    vs = [variants.load(Path(p)) for p in args.variant]
    records = ds.load(Path(args.dataset))
    if args.author_family:
        family = args.author_family.casefold()
        candidate_families = {v.family.casefold() for v in vs[1:]}
        if (
            vs[0].family.casefold() != family
            or not candidate_families
            or ({family, ""} & candidate_families)
        ):
            raise ValueError(
                "inversion needs a same-family baseline and different-family candidates"
            )
        records = [record for record in records if _authored_by(record, family)]
        if not records:
            raise ValueError(f"no records with only {family!r} author signals")
    result = cmp.compare(
        records,
        vs,
        _reviewers(vs, args.wiki_db),
        runs=args.runs,
        cost_tolerance=args.cost_tolerance,
        include_unaudited=args.include_unaudited,
        out_dir=Path(args.out) if args.out else None,
    )
    print(cmp.format_comparison(result))
    return 0


def _authored_by(record: ds.DatasetRecord, family: str) -> bool:
    messages = inversion.commit_messages(Repo(Path(record.repo)), record.head_ref, record.base_ref)
    branch = record.meta.get("head_branch")
    signals = inversion.detect(messages, branch if isinstance(branch, str) else None)
    return {signal.family.casefold() for signal in signals} == {family}


def cmd_sweep(args: argparse.Namespace) -> int:
    from areview.llm.openai_compat import LLMConfig

    base = variants.load(Path(args.variant))
    if base.mode != "agent":
        raise ValueError("the effort sweep needs an agent-mode variant")
    cfg = LLMConfig.from_env(
        cheap_model=base.cheap_model or None,
        frontier_model=base.frontier_model or None,
        verify_model=base.verify_model or None,
    )
    base = replace(
        base,
        cheap_model=cfg.cheap_model,
        frontier_model=cfg.frontier_model,
        verify_model=cfg.verify_model or "",
    )
    state = Path(args.state)
    from_variant = _reviewers([base], args.wiki_db)
    if not args.force and not sw.needs_rerun(state, base):
        stored = json.loads(state.read_text())
        print(
            f"models unchanged since the last sweep (fingerprint {stored['fingerprint']}); "
            f"recommended effort {stored['recommended']}. Use --force to re-run."
        )
        return 0
    result = sw.sweep(
        ds.load(Path(args.dataset)),
        base,
        from_variant,
        levels=args.levels.split(","),
        stages=args.stages.split(","),
        runs=args.runs,
        split=None if args.split == "all" else args.split,
        include_unaudited=args.include_unaudited,
    )
    sw.save(state, result)
    print(sw.format_sweep(result))
    return 0


def cmd_inversion(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    msgs = inversion.commit_messages(repo, args.rev, args.base)
    prefixes = dict(inversion.DEFAULT_BRANCH_PREFIXES)
    for item in args.prefix or []:
        prefix, _, family = item.partition("=")
        if not prefix or not family:
            raise ValueError(f"--prefix wants PREFIX=FAMILY, got {item!r}")
        prefixes[prefix] = family
    signals = inversion.detect(msgs, args.branch, prefixes)
    out: dict[str, Any] = {
        "author_families": sorted({s.family for s in signals}),
        "signals": [s.__dict__ for s in signals],
    }
    if args.reviewer_family:
        out["reviewer_family"] = inversion.pick_reviewer_family(
            out["author_families"], args.reviewer_family
        )
    print(json.dumps(out, indent=2))
    return 0


def cmd_nightly(args: argparse.Namespace) -> int:
    from areview.store import Store

    store = Store(args.store)
    checkout = Repo(Path(args.checkout))
    candidates = nightly.ledger_candidates(store, args.repo, checkout)
    if args.batch_submit or args.batch_id:
        from openai import OpenAI, OpenAIError

        from areview.experiments import nightly_batch

        if args.batch_submit and args.dry_run:
            raise ValueError("batch submission uploads source; omit --dry-run to submit")
        if args.batch_limit < 1:
            raise ValueError("batch limit must be positive")
        filed = nightly.filed_ids(store, args.repo)
        requests = nightly_batch.prepare(
            checkout,
            (c for c in candidates if c.entry.finding_id not in filed),
            args.batch_ref,
        )
        if args.batch_submit and not requests:
            print("No backlog findings match the checkout for batch verification.")
            return 0
        try:
            with OpenAI(
                base_url=os.environ.get("AREVIEW_BASE_URL"),
                api_key=os.environ.get("AREVIEW_API_KEY"),
            ) as client:
                if args.batch_submit:
                    prepared = requests[: args.batch_limit]
                    batch_id = nightly_batch.submit(client, args.repo, prepared, args.batch_submit)
                    print(f"batch_id={batch_id} submitted={len(prepared)}")
                    return 0
                collected = nightly_batch.collect(client, args.repo, args.batch_id, requests)
        except OpenAIError as error:
            print(f"nightly batch incomplete: {type(error).__name__}", file=sys.stderr)
            return 3
        print(
            f"batch_id={args.batch_id} status={collected.status} confirmed={len(collected.confirmed)}"
        )
        if collected.status != "completed":
            return 3 if collected.status in {"cancelled", "expired", "failed"} else 0
        candidates = collected.confirmed
        if not candidates:
            return 0
    if args.dry_run:
        from areview.github.fake import FakeGitHub

        gh: Any = FakeGitHub()  # never called in dry-run; keeps the code path credential-free
    else:
        from areview.github.client import HttpGitHub

        token = os.environ.get(args.token_env)
        if not token:
            print(f"set {args.token_env} (issues:write) or use --dry-run", file=sys.stderr)
            return 2
        gh = HttpGitHub(token)
    r = nightly.run_nightly(store, gh, candidates, args.max_issues, dry_run=args.dry_run)
    print(
        f"candidates={len(candidates)} filed={len(r.filed)} would_file={len(r.would_file)} "
        f"already_filed={len(r.already_filed)} deferred={len(r.deferred)}"
    )
    return 0


def cmd_prepare_wiki(args: argparse.Namespace) -> int:
    from areview.evaluation.labels import load_labels
    from areview.experiments import wiki_prep

    labels = load_labels(Path(args.labels)) if args.labels else None
    prepared = wiki_prep.prepare(ds.load(Path(args.dataset)), Path(args.wiki_db), labels)
    wiki_prep.write(prepared.records, Path(args.out))
    print(json.dumps(prepared.to_dict(), indent=2))
    return 0


def cmd_refusal_smoke(args: argparse.Namespace) -> int:
    from areview.experiments import smoke

    variant = variants.load(Path(args.variant))
    if variant.mode != "agent":
        raise ValueError("the refusal smoke test needs an agent-mode variant")
    rows = smoke.run(variants.reviewer_for(variant, variants.live_llm_factory))
    for row in rows:
        print(f"{row.pr_id:<48} {row.status} {row.detail}")
    failed = [r for r in rows if r.status != "complete"]
    print(f"{len(rows) - len(failed)}/{len(rows)} security and injection records reviewed")
    return 1 if failed else 0


def register(subparsers: Any) -> None:
    p = subparsers.add_parser("experiments", help="A/B runs, effort sweep, inversion, nightly")
    sub = p.add_subparsers(dest="ecmd", required=True)

    def eval_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--dataset", required=True, help=".jsonl file or directory of them")
        sp.add_argument("--runs", type=int, default=3)
        sp.add_argument("--include-unaudited", action="store_true")
        sp.add_argument(
            "--wiki-db",
            help="wiki data from the eval bases, keyed by record meta.wiki_key or checkout name",
        )

    sp = sub.add_parser("compare", help="A/B variants on train and test with keep/revert")
    eval_args(sp)
    sp.add_argument(
        "--variant", action="append", required=True, help="TOML/JSON; first is the baseline"
    )
    sp.add_argument("--cost-tolerance", type=float, default=0.10, help="D12 equal-cost band")
    sp.add_argument(
        "--author-family",
        help="evaluate inversion on records with only this author family in trailers or meta.head_branch",
    )
    sp.add_argument("--out", help="directory for per-variant reports and comparison.json")
    sp.set_defaults(func=cmd_compare)

    sp = sub.add_parser("sweep", help="effort sweep for analyze/verify (Q19)")
    eval_args(sp)
    sp.add_argument("--variant", required=True, help="base variant TOML/JSON (agent mode)")
    sp.add_argument("--levels", default=",".join(variants.EFFORT_LEVELS))
    sp.add_argument("--stages", default=",".join(sw.SWEPT_STAGES))
    sp.add_argument("--split", choices=["train", "test", "all"], default="test")
    sp.add_argument("--state", default="eval/experiments/sweep.json", help="stored sweep result")
    sp.add_argument("--force", action="store_true", help="re-run even if the models are unchanged")
    sp.set_defaults(func=cmd_sweep)

    sp = sub.add_parser("prepare-wiki", help="build base-commit wikis for a wiki on/off run")
    sp.add_argument("--dataset", required=True)
    sp.add_argument("--wiki-db", required=True, help="new SQLite file")
    sp.add_argument("--out", required=True, help="dataset copy with meta.wiki_key set")
    sp.add_argument("--labels", help="confirmed labels to attach as past bugs (train, earlier)")
    sp.set_defaults(func=cmd_prepare_wiki)

    sp = sub.add_parser("refusal-smoke", help="fail if the models refuse security review (Q20)")
    sp.add_argument("--variant", required=True, help="agent-mode variant TOML/JSON")
    sp.set_defaults(func=cmd_refusal_smoke)

    sp = sub.add_parser("inversion", help="detect the author model of a change (D12)")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--rev", required=True)
    sp.add_argument("--base", help="read every commit in base..rev instead of rev alone")
    sp.add_argument("--branch", help="PR head branch name")
    sp.add_argument("--prefix", action="append", help="extra branch prefix, PREFIX=FAMILY")
    sp.add_argument(
        "--reviewer-family",
        action="append",
        help="configured reviewer families, in preference order",
    )
    sp.set_defaults(func=cmd_inversion)

    sp = sub.add_parser("nightly", help="file issues for pre-existing bugs (D11)")
    sp.add_argument("--repo", required=True, help="owner/name")
    sp.add_argument("--store", default="areview.db", help="SQLite store with the findings ledger")
    sp.add_argument("--checkout", default=".", help="local clone used for git blame")
    sp.add_argument("--max-issues", type=int, default=3, help="K: issues per night")
    sp.add_argument("--dry-run", action="store_true", help="print instead of filing")
    sp.add_argument("--token-env", default="AREVIEW_GITHUB_TOKEN")
    batch = sp.add_mutually_exclusive_group()
    batch.add_argument("--batch-submit", metavar="MODEL", help="submit OpenAI Batch verification")
    batch.add_argument("--batch-id", help="file issues for matching completed confirmations")
    sp.add_argument(
        "--batch-ref", default="HEAD", help="checkout ref with current default-branch code"
    )
    sp.add_argument("--batch-limit", type=int, default=100, help="maximum requests per submission")
    sp.set_defaults(func=cmd_nightly)

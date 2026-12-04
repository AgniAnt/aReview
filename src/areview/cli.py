"""Command-line entry point.

    areview impact  --repo . --base main --head HEAD
    areview review  --repo . --base main --head HEAD [--mode agent] [--out runs/x]
    areview eval    --dataset eval/seeds --mode deterministic --runs 3 --split test
    areview dataset make-seeds --out eval/seeds
    areview dataset harvest-reverts --repo eval/corpus/psf_requests --out eval/reverts

Exit codes for `review`: 0 complete, 3 review incomplete, 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from areview.agent.profiles import PROFILES
from areview.agent.review import ExternalFinding, ReviewOptions, ReviewRun, review
from areview.evaluation import dataset as ds
from areview.evaluation import harness, seeds
from areview.impact.git import GitError, Repo
from areview.impact.pipeline import run_impact
from areview.llm.base import ToolSpec, strict_object
from areview.schema.bugs import Bug
from areview.schema.ledger import Disposition, LedgerEntry
from areview.schema.result import Complete
from areview.tester.after_review import verify_after_review
from areview.tester.cli import run_tester
from areview.tester.runner import TesterReport

EXIT_INCOMPLETE = 3


def _add_llm_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("model (agent mode; OpenAI-compatible endpoint)")
    g.add_argument("--base-url", help="overrides AREVIEW_BASE_URL")
    g.add_argument("--cheap-model", help="overrides AREVIEW_CHEAP_MODEL")
    g.add_argument("--frontier-model", help="overrides AREVIEW_FRONTIER_MODEL")
    g.add_argument("--fallback-model", help="overrides AREVIEW_FALLBACK_MODEL")
    g.add_argument("--max-tokens", type=int, help="token cap per review (default 2,000,000)")
    g.add_argument("--max-usd", type=float, help="spend cap per review (needs AREVIEW_PRICES)")


def _make_llm(args: argparse.Namespace):  # type: ignore[no-untyped-def]
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM

    cfg = LLMConfig.from_env(
        base_url=args.base_url,
        cheap_model=args.cheap_model,
        frontier_model=args.frontier_model,
        fallback_model=args.fallback_model,
        max_total_tokens=args.max_tokens,
        max_usd=args.max_usd,
    )
    return OpenAICompatLLM(cfg)


def _review_opts(args: argparse.Namespace) -> ReviewOptions:
    prior: frozenset[str] = frozenset()
    if getattr(args, "prior_ledger", None):
        entries = [
            LedgerEntry.model_validate(e) for e in json.loads(Path(args.prior_ledger).read_text())
        ]
        prior = frozenset(e.finding_id for e in entries if e.disposition is Disposition.POSTED)
    desc = ""
    if getattr(args, "pr_description", None):
        desc = Path(args.pr_description).read_text()
    opts = ReviewOptions(
        mode=args.mode,
        depth=args.depth,
        max_findings=args.max_findings,
        pr_description=desc,
        prior_posted=prior,
        analyze_effort=getattr(args, "analyze_effort", None),
        profiles=tuple(args.profile or ()),
        select_flows=getattr(args, "select_flows", False),
    )
    if getattr(args, "external_findings", None):
        values = json.loads(Path(args.external_findings).read_text())
        opts.external_findings = [
            ExternalFinding(v["source"], Bug.model_validate(v["bug"]), v["symbol"], v["evidence"])
            for v in values
        ]
    if getattr(args, "wiki_snapshot", None):
        from areview.wiki.tools import snapshot_tools

        opts.extra_tools.extend(snapshot_tools(Path(args.wiki_snapshot), args.wiki_repo))
    if opts.mode == "agent" and getattr(args, "wiki_config", None):
        from areview.wiki.tools import configured_readonly_tools

        slug = args.wiki_repo or Path(args.repo).resolve().name
        opts.extra_tools.extend(configured_readonly_tools(Path(args.wiki_config), slug))
    if getattr(args, "linked_tickets", None):
        tickets = Path(args.linked_tickets).read_text()
        opts.extra_tools.append(
            ToolSpec(
                "linked_tickets",
                "Linked issues for background on the change. Report bugs in the code.",
                strict_object({}),
                lambda _: tickets,
            )
        )
    return opts


def cmd_impact(args: argparse.Namespace) -> int:
    report = run_impact(Repo(Path(args.repo)), args.base, args.head, depth=args.depth)
    print(json.dumps(report.to_dict(), indent=2))
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    base, head = repo.resolve(args.base), repo.resolve(args.head)  # bad refs are usage errors
    opts = _review_opts(args)
    if args.trusted_base:
        opts.trusted_base = repo.resolve(args.trusted_base)
    llm = _make_llm(args) if opts.mode == "agent" else None
    run = review(repo, base, head, opts, llm)
    if args.out:
        run.save(Path(args.out))
    print(run.result.to_json())
    if run.injection_flags:
        print(
            f"warning: {len(run.injection_flags)} possible prompt-injection phrase(s) in PR text",
            file=sys.stderr,
        )
    return 0 if isinstance(run.result, Complete) else EXIT_INCOMPLETE


def _run_flows(
    rec: ds.DatasetRecord, observed: Sequence[str] = (), picked: Sequence[str] = ()
) -> TesterReport:
    """Run the record's own flows (base then head) on the host. Trusted records only."""
    with TemporaryDirectory(prefix="areview-eval-flows-") as out:
        return run_tester(Path(rec.repo), rec.base_ref, rec.head_ref, Path(out), observed, picked)


def _flow_findings(rec: ds.DatasetRecord) -> list[ExternalFinding]:
    report = _run_flows(rec)
    if report.incomplete:
        raise RuntimeError(f"{rec.pr_id}: tester incomplete: {report.incomplete}")
    return report.findings


def cmd_eval(args: argparse.Namespace) -> int:
    records = ds.load(Path(args.dataset))
    opts = _review_opts(args)
    llm_args = args if opts.mode == "agent" else None

    selection = args.flow_selection
    if selection != "paths" and not args.tester:
        raise ValueError("--flow-selection needs --tester")
    if selection == "model" and opts.mode != "agent":
        raise ValueError("--flow-selection model needs --mode agent")

    def reviewer(rec: ds.DatasetRecord) -> ReviewRun:
        llm = _make_llm(llm_args) if llm_args is not None else None  # fresh budget per review
        record_opts = replace(
            opts,
            pr_description=str(rec.meta.get("pr_description", opts.pr_description)),
            external_findings=_flow_findings(rec) if args.tester and selection == "paths" else [],
            select_flows=selection == "model",
        )
        repo = Repo(Path(rec.repo))
        run = review(repo, rec.base_ref, rec.head_ref, record_opts, llm)
        if selection == "paths":
            return run
        run, tested = verify_after_review(
            run,
            repo,
            rec.base_ref,
            rec.head_ref,
            lambda observed, picked: _run_flows(rec, observed, picked),
            max_findings=record_opts.max_findings,
        )
        if tested.incomplete:
            raise RuntimeError(f"{rec.pr_id}: tester incomplete: {tested.incomplete}")
        return run

    split = None if args.split == "all" else args.split
    save_dir = Path(args.out) / "runs" if args.out else None
    result = harness.evaluate(
        records,
        reviewer,
        runs=args.runs,
        split=split,
        include_unaudited=args.include_unaudited,
        save_dir=save_dir,
    )
    print(harness.format_report(result))
    if args.out:
        Path(args.out).mkdir(parents=True, exist_ok=True)
        (Path(args.out) / "report.json").write_text(json.dumps(result, indent=2) + "\n")
    return 0


def cmd_make_seeds(args: argparse.Namespace) -> int:
    out = Path(args.out)
    if out.exists() and any(out.iterdir()):
        print(f"{out} is not empty; choose an empty directory", file=sys.stderr)
        return 2
    records = seeds.build_all(out)
    print(f"wrote {len(records)} seed repos and {out / 'dataset.jsonl'}")
    return 0


def cmd_harvest(args: argparse.Namespace) -> int:
    from areview.evaluation.harvest import harvest_reverts

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    total = 0
    for repo_path in map(Path, args.repo):
        records, stats = harvest_reverts(
            repo_path, limit=args.limit, max_commits=args.max_commits, max_lines=args.max_lines
        )
        ds.assign_splits(records)
        target = out / f"{repo_path.name}.jsonl"
        target.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records))
        print(stats.row())
        total += len(records)
    print(f"wrote {total} unaudited revert records to {out}/; label and audit them before use")
    return 0


def cmd_harvest_fixes(args: argparse.Namespace) -> int:
    from areview.evaluation.szz import harvest_fixes

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    total = 0
    for repo_path in map(Path, args.repo):
        records, stats = harvest_fixes(
            repo_path, limit=args.limit, max_commits=args.max_commits, max_lines=args.max_lines
        )
        ds.assign_splits(records)
        target = out / f"{repo_path.name}.szz.jsonl"
        target.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records))
        print(stats.row())
        total += len(records)
    print(f"wrote {total} unaudited fix-derived records to {out}/; label and audit them before use")
    return 0


def _select(records: list[ds.DatasetRecord], args: argparse.Namespace) -> list[ds.DatasetRecord]:
    if getattr(args, "only", None):
        wanted = set(args.only)
        records = [r for r in records if r.pr_id in wanted]
    if getattr(args, "min_signal", None) is not None:
        records = [r for r in records if int(r.meta.get("bug_signal", 1)) >= args.min_signal]
    if getattr(args, "max", None):
        records = records[: args.max]
    return records


def cmd_label(args: argparse.Namespace) -> int:
    from areview.evaluation.labeler import label_records
    from areview.llm.openai_compat import LLMConfig, OpenAICompatLLM

    records = _select(ds.load(Path(args.records)), args)
    cfg = LLMConfig.from_env(
        base_url=args.base_url,
        cheap_model=args.cheap_model,
        frontier_model=args.frontier_model,
        fallback_model=args.fallback_model,
        max_total_tokens=args.max_tokens,
        max_usd=args.max_usd,
    )
    labeler = f"{cfg.frontier_model} via areview dataset label"
    print(
        f"labelling {len(records)} records with {cfg.frontier_model} -> {args.out}", file=sys.stderr
    )

    def show(label, rec, err):  # type: ignore[no-untyped-def]
        if label is None:
            print(f"  FAIL {rec.pr_id}: {err}", file=sys.stderr)
        else:
            where = ", ".join(f"{b.changed_file}:{b.changed_lines}" for b in label.known_bugs)
            print(
                f"  {label.verdict.value:<8} {label.confidence:.2f} {rec.pr_id} {where}",
                file=sys.stderr,
            )

    stats, usage = label_records(
        records,
        lambda: OpenAICompatLLM(cfg),
        Path(args.out),
        labeler,
        workers=args.workers,
        fetch_issues=not args.no_issues,
        on_done=show,
    )
    tokens = sum(u.get("prompt_tokens", 0) + u.get("completion_tokens", 0) for u in usage)
    usd = [u["usd"] for u in usage if u.get("usd") is not None]
    cost = f", ${sum(usd):.2f}" if usd else ""
    print(
        f"labelled={stats.labelled} failed={stats.failed} skipped(already labelled)={stats.skipped} tokens={tokens}{cost}"
    )
    return 0 if stats.failed == 0 else 1


def cmd_confirm(args: argparse.Namespace) -> int:
    """Interactive review of proposed labels; writes decisions back to the labels file."""
    from areview.evaluation.labels import LabelStatus, load_labels, save_labels

    labels = load_labels(Path(args.labels))
    records = {r.pr_id: r for r in ds.load(Path(args.records))}
    reviewer = (
        args.reviewer or Repo(Path(".")).git("config", "user.name", check=False).strip() or "human"
    )
    pending = [
        lb for lb in labels.values() if lb.status is LabelStatus.PROPOSED and lb.pr_id in records
    ]
    pending.sort(key=lambda lb: (lb.verdict.value != "bug", -lb.confidence))
    print(f"{len(pending)} proposed labels. a=accept r=reject u=mark unsure s=skip q=quit")
    for i, lb in enumerate(pending, 1):
        rec = records[lb.pr_id]
        m = rec.meta
        print("\n" + "=" * 100)
        print(f"[{i}/{len(pending)}] {lb.pr_id}   origin: {m.get('origin')}")
        print(
            f"change:  {rec.head_ref[:12]}  {m.get('reverted_subject') or m.get('introducing_subject', '')}"
        )
        print(f"why:     {rec.reason}")
        print(f"label:   {lb.verdict.value} (confidence {lb.confidence:.2f}) by {lb.labeler}")
        for b in lb.known_bugs:
            print(f"         {b.bug_category.value:<22} {b.changed_file}:{b.changed_lines}")
        print(f"because: {lb.rationale}")
        if lb.evidence:
            print(f"evidence: {', '.join(lb.evidence)}")
        print(f"inspect: git -C {rec.repo} show {rec.head_ref[:12]}")
        while True:
            choice = input("decision [a/r/u/s/q]: ").strip().lower()
            if choice in ("a", "r", "u", "s", "q"):
                break
        if choice == "q":
            break
        if choice == "s":
            continue
        if choice == "a":
            lb.status, lb.confirmed_by = LabelStatus.CONFIRMED, reviewer
        elif choice == "r":
            lb.status, lb.confirmed_by = LabelStatus.REJECTED, reviewer
        else:
            lb.verdict, lb.known_bugs, lb.confirmed_by = "unsure", [], reviewer  # type: ignore[assignment]
        save_labels(Path(args.labels), list(labels.values()))
    counts = {s.value: sum(lb.status is s for lb in labels.values()) for s in LabelStatus}
    print(f"\nsaved {args.labels}: {counts}")
    return 0


def cmd_apply_labels(args: argparse.Namespace) -> int:
    from areview.evaluation.labels import apply_labels, load_labels

    records = ds.load(Path(args.records))
    labels = load_labels(Path(args.labels))
    out = apply_labels(records, labels, include_proposed=args.include_proposed)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text("".join(json.dumps(r.to_dict()) + "\n" for r in out))
    audited = sum(r.audited for r in out)
    bugs = sum(bool(r.known_bugs) for r in out)
    print(
        f"wrote {len(out)} labelled records ({audited} confirmed, {bugs} with bugs) to {args.out}"
    )
    return 0


def cmd_agreement(args: argparse.Namespace) -> int:
    from areview.evaluation.labeler import agreement
    from areview.evaluation.labels import load_labels

    result = agreement(load_labels(Path(args.a)), load_labels(Path(args.b)))
    for row in result["rows"]:
        mark = "" if row["a"] == row["b"] else "  <-- differs"
        loc = (
            ""
            if row["location_overlap"] is None
            else f" location_overlap={row['location_overlap']}"
        )
        print(f"{row['pr_id']:<45} {row['a']:<8} {row['b']:<8}{loc}{mark}")
    va, la = result["verdict_agreement"], result["location_agreement"]
    print(
        f"\nshared={result['shared']} verdict_agreement={'n/a' if va is None else f'{va:.0%}'} "
        f"location_agreement={'n/a' if la is None else f'{la:.0%}'} (on {result['both_bug']} both-bug records)"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="areview", description="AI-assisted code review")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--depth", type=int, default=2, help="call-graph depth")

    sp = sub.add_parser("impact", help="run change-impact analysis and print JSON")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--base", required=True)
    sp.add_argument("--head", required=True)
    common(sp)
    sp.set_defaults(func=cmd_impact)

    def review_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--mode", choices=["deterministic", "agent"], default="deterministic")
        sp.add_argument("--max-findings", type=int, default=10)
        sp.add_argument("--out", help="directory for result, ledger, impact, trajectory")
        sp.add_argument(
            "--profile",
            action="append",
            choices=sorted(PROFILES),
            help="agent mode: add a specialised defensive review pass (repeatable)",
        )
        common(sp)
        _add_llm_args(sp)

    sp = sub.add_parser("review", help="review base..head and print the bugs JSON")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--base", required=True)
    sp.add_argument("--head", required=True)
    sp.add_argument(
        "--trusted-base",
        help="target-branch ref for review.md and the flow map (default: --base)",
    )
    sp.add_argument("--pr-description", help="file containing the PR description (untrusted)")
    sp.add_argument("--prior-ledger", help="ledger.json from an earlier round; suppresses re-posts")
    sp.add_argument("--analyze-effort", choices=["low", "medium", "high", "max"])
    sp.add_argument(
        "--select-flows",
        action="store_true",
        help="agent mode: record which approved flows the model asks the tester to run",
    )
    sp.add_argument("--external-findings", help=argparse.SUPPRESS)
    sp.add_argument("--wiki-snapshot", help=argparse.SUPPRESS)
    sp.add_argument("--wiki-repo", help="repository name for local wiki lookups")
    sp.add_argument("--wiki-config", help="trusted local config for read-only wiki and MCP tools")
    sp.add_argument("--linked-tickets", help=argparse.SUPPRESS)
    review_args(sp)
    sp.set_defaults(func=cmd_review)

    sp = sub.add_parser("eval", help="score a reviewer on a dataset")
    sp.add_argument("--dataset", required=True, help=".jsonl file or directory of them")
    sp.add_argument("--runs", type=int, default=3)
    sp.add_argument("--split", choices=["train", "test", "all"], default="test")
    sp.add_argument("--include-unaudited", action="store_true")
    sp.add_argument(
        "--tester",
        action="store_true",
        help="also run each record's base-branch flows on this host (trusted repos only)",
    )
    sp.add_argument(
        "--flow-selection",
        choices=["paths", "analysis", "model"],
        default="paths",
        help="with --tester: choose flows by changed paths (before review), or after review "
        "from observed behaviour, optionally with the model-assisted selector",
    )
    review_args(sp)
    sp.set_defaults(func=cmd_eval)

    dp = sub.add_parser("dataset", help="build eval datasets")
    dsub = dp.add_subparsers(dest="dcmd", required=True)
    sp = dsub.add_parser("make-seeds", help="create synthetic seed repos and dataset.jsonl")
    sp.add_argument("--out", required=True)
    sp.set_defaults(func=cmd_make_seeds)
    sp = dsub.add_parser("harvest-reverts", help="find reverted commits in git repos")
    sp.add_argument("--repo", required=True, action="append", help="repeat for several repos")
    sp.add_argument("--out", required=True, help="directory; writes one <repo>.jsonl per repo")
    sp.add_argument("--limit", type=int, default=200, help="max records per repo")
    sp.add_argument("--max-commits", type=int, default=50_000, help="history depth to scan")
    sp.add_argument("--max-lines", type=int, default=1500, help="skip larger changes")
    sp.set_defaults(func=cmd_harvest)

    sp = dsub.add_parser("harvest-fixes", help="find bug-introducing commits via fix commits (SZZ)")
    sp.add_argument("--repo", required=True, action="append", help="repeat for several repos")
    sp.add_argument("--out", required=True, help="directory; writes <repo>.szz.jsonl per repo")
    sp.add_argument("--limit", type=int, default=100, help="max records per repo")
    sp.add_argument("--max-commits", type=int, default=5000, help="history depth to scan")
    sp.add_argument("--max-lines", type=int, default=800, help="skip larger changes")
    sp.set_defaults(func=cmd_harvest_fixes)

    sp = dsub.add_parser("label", help="propose labels with a model (OpenAI-compatible endpoint)")
    sp.add_argument(
        "--records", required=True, help=".jsonl file or directory of harvested records"
    )
    sp.add_argument(
        "--out", required=True, help="labels .jsonl (appended; resumes where it stopped)"
    )
    sp.add_argument("--only", action="append", help="label only this pr_id (repeatable)")
    sp.add_argument("--min-signal", type=int, help="revert records only: minimum bug_signal")
    sp.add_argument("--max", type=int, help="label at most this many records")
    sp.add_argument("--workers", type=int, default=4)
    sp.add_argument("--no-issues", action="store_true", help="do not fetch linked issues with gh")
    _add_llm_args(sp)
    sp.set_defaults(func=cmd_label, max_tokens=None)

    sp = dsub.add_parser("confirm", help="review proposed labels interactively")
    sp.add_argument("--labels", required=True)
    sp.add_argument("--records", required=True)
    sp.add_argument("--reviewer", help="name recorded as confirmed_by (default: git user.name)")
    sp.set_defaults(func=cmd_confirm)

    sp = dsub.add_parser("apply-labels", help="merge labels into records for eval")
    sp.add_argument("--records", required=True)
    sp.add_argument("--labels", required=True)
    sp.add_argument("--out", required=True, help="output .jsonl")
    sp.add_argument(
        "--include-proposed",
        action="store_true",
        help="also apply unconfirmed labels (audited=false)",
    )
    sp.set_defaults(func=cmd_apply_labels)

    sp = dsub.add_parser("agreement", help="compare two label files (e.g. model vs human)")
    sp.add_argument("--a", required=True)
    sp.add_argument("--b", required=True)
    sp.set_defaults(func=cmd_agreement)

    # Phase modules register their own subcommands: each exposes register(subparsers).
    import importlib

    for name in EXTENSIONS:
        try:
            mod = importlib.import_module(name)
        except ModuleNotFoundError as e:
            if e.name is None or not name.startswith(e.name):
                raise  # a missing dependency inside the module, not a missing module
            continue
        mod.register(sub)
    return p


EXTENSIONS = (
    "areview.github.cli",  # Phase 4: webhook server, worker, poster
    "areview.sandbox.cli",  # Phase 4: sandbox runner, model proxy
    "areview.feedback.cli",  # Phase 5: addressed rate, outcomes, comment filter, metrics
    "areview.tester.cli",  # Phase 6: autonomous tester
    "areview.wiki.cli",  # Phase 7: living wiki, tickets/MCP context
    "areview.risk.cli",  # Phase 8: risk scoring and gating
    "areview.experiments.cli",  # Phase 9: A/B, effort sweep, inversion, nightly sweep
)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc: int = args.func(args)
    except (GitError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return rc


if __name__ == "__main__":
    sys.exit(main())

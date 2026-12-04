"""LLM-assisted labelling of harvested records (plan §4.1).

For each record the model sees why the change was reverted or fixed, the
change's diff, the fix diffs (SZZ records), linked issue text, and the
candidate locations. It can read files at the change, its parent, or the fix.
It proposes a `Label`; a person confirms it with `areview dataset confirm`.

The labeller is itself a model and needs its own accuracy check: compare its
proposals with human-confirmed labels (`agreement`) before trusting it at scale.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from areview.context.untrusted import UNTRUSTED_PREAMBLE, wrap
from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.harvest import _is_source
from areview.evaluation.labels import Label, LabelVerdict, check_consistency
from areview.impact.git import GitError, Repo
from areview.llm.base import LLM, LLMError, StageConfig, Tier, ToolSpec, strict_object
from areview.schema.bugs import BugCategory

LABEL_STAGE = StageConfig("label", Tier.FRONTIER, effort="high", max_turns=14)
MAX_DIFF_CHARS = 40_000
MAX_FIX_DIFF_CHARS = 12_000
MAX_ISSUE_CHARS = 4_000

SYSTEM = f"""You label code changes for a code-review benchmark.

You get one change (a commit) that was later reverted or fixed. Decide whether the change \
introduced a real defect, and if so where:

- verdict "bug": the change, as committed, makes the software behave wrongly: wrong results, \
crashes or errors on valid input, broken callers, security holes, data loss, or behaviour \
that the later revert/fix explicitly calls a regression. List each buggy location as a file \
changed by this commit and the line or range at the commit ("5" or "5-11"), choosing from the \
candidate locations when possible. Keep locations tight: the lines a reviewer should have \
flagged, not the whole function.
- verdict "not_bug": reverted or changed for another reason: release timing, design \
preference, refactoring, test-only problems, flaky CI, or a feature that was rewritten, with \
no defect in the committed code. known_bugs must be empty.
- verdict "unsure": the evidence does not settle it. known_bugs must be empty.

For fix-derived records, the later fix changed lines this commit wrote; that is a hint, not \
proof. Fixes also touch lines for refactoring or follow-up features. Confirm that the blamed \
lines were actually wrong.

Categories: contract-mismatch (signature or interface change breaks callers), \
missing-caller-update (callers not updated for an intended change), unhandled-error-path \
(new path can raise or fail without handling), logic-error (wrong result or crash on valid \
input), security, data-integrity. Performance-only regressions are "unsure".

Cite evidence: commit SHAs, file:line, issue numbers. Set confidence from 0 to 1. Use the \
tools to read code when the diff is not enough. Then call submit_label once.

{UNTRUSTED_PREAMBLE}"""


def _git(repo: Repo, *args: str) -> str:
    try:
        return repo.git(*args)
    except GitError as e:
        return f"(git error: {e})"


def _source_diff(repo: Repo, base: str, head: str, limit: int) -> str:
    files = [f for f in _git(repo, "diff", "--name-only", base, head).split() if _is_source(f)]
    if not files:
        return "(no source changes)"
    text = _git(repo, "diff", "-U3", "--no-color", base, head, "--", *files)
    return text if len(text) <= limit else text[:limit] + f"\n... (truncated, {len(text)} chars)"


def fetch_issue(origin: str | None, number: str) -> str | None:
    """Fetch a GitHub issue or PR title and body with `gh`. Returns None if unavailable."""
    if not origin or "github.com" not in origin:
        return None
    slug = origin.rstrip("/").removesuffix(".git").split("github.com")[-1].lstrip(":/")
    try:
        proc = subprocess.run(
            ["gh", "issue", "view", number, "--repo", slug, "--json", "title,body,state"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    body = (data.get("body") or "")[:MAX_ISSUE_CHARS]
    return f"#{number} [{data.get('state')}] {data.get('title')}\n{body}"


def build_brief(record: DatasetRecord, repo: Repo, fetch_issues: bool = True) -> str:
    m = record.meta
    parts = [f"Record: {record.pr_id} (source: {record.source})"]
    parts.append(
        "Change under review:\n"
        + wrap(
            "commit message", _git(repo, "log", "-1", "--format=%H%n%B", record.head_ref).strip()
        )
    )
    if record.source == "revert":
        parts.append(
            "Why it was reverted:\n" + wrap("revert message", str(m.get("revert_message", "")))
        )
    for fix in m.get("fixes", [])[:3]:
        msg = _git(repo, "log", "-1", "--format=%H%n%B", fix["sha"]).strip()
        diff = _source_diff(repo, f"{fix['sha']}^", fix["sha"], MAX_FIX_DIFF_CHARS)
        parts.append(
            f"Later fix {fix['sha'][:12]}:\n"
            + wrap("fix message", msg)
            + "\n"
            + wrap("fix diff", diff)
        )
    if fetch_issues:
        for ref in list(m.get("refs", []))[:2]:
            issue = fetch_issue(m.get("origin"), str(ref))
            if issue:
                parts.append("Linked issue:\n" + wrap(f"issue {ref}", issue))
    parts.append(
        "Diff of the change (source files):\n"
        + wrap("diff", _source_diff(repo, record.base_ref, record.head_ref, MAX_DIFF_CHARS))
    )
    parts.append(
        "Candidate locations (changed hunks at the commit):\n"
        + json.dumps(m.get("candidate_locations", []), indent=0)
    )
    if m.get("szz_locations"):
        parts.append(
            "Lines the later fix changed, blamed to this commit:\n"
            + json.dumps(m["szz_locations"], indent=0)
        )
    return "\n\n".join(parts)


def _tools(record: DatasetRecord, repo: Repo) -> list[ToolSpec]:
    refs = {"commit": record.head_ref, "parent": record.base_ref}
    for i, fix in enumerate(record.meta.get("fixes", [])[:3]):
        refs[f"fix{i + 1}"] = fix["sha"]

    def read_file(args: dict[str, Any]) -> str:
        ref = refs.get(str(args["ref"]))
        if ref is None:
            return f"error: ref must be one of {sorted(refs)}"
        src = repo.show(ref, str(args["path"]))
        if src is None:
            return f"error: {args['path']} does not exist at {args['ref']}"
        lines = src.splitlines()
        start = max(int(args.get("start_line") or 1), 1)
        end = min(int(args.get("end_line") or len(lines)), len(lines), start + 399)
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
        return wrap(f"{args['path']}@{args['ref']}", body)

    def grep(args: dict[str, Any]) -> str:
        hits = repo.grep(record.head_ref, str(args["pattern"]), args.get("path_glob") or None)
        return wrap("grep", "\n".join(hits[:60])) if hits else "no matches"

    nullable_int = {"type": ["integer", "null"]}
    return [
        ToolSpec(
            "read_file",
            f"Read a file at a ref: {', '.join(sorted(refs))}. Lines are numbered.",
            strict_object(
                {
                    "ref": {"type": "string", "enum": sorted(refs)},
                    "path": {"type": "string"},
                    "start_line": nullable_int,
                    "end_line": nullable_int,
                }
            ),
            read_file,
        ),
        ToolSpec(
            "grep",
            "Search the repository at the commit (git grep -E).",
            strict_object(
                {"pattern": {"type": "string"}, "path_glob": {"type": ["string", "null"]}}
            ),
            grep,
        ),
    ]


TERMINAL = ToolSpec(
    "submit_label",
    "Submit the label for this record.",
    strict_object(
        {
            "verdict": {"type": "string", "enum": [v.value for v in LabelVerdict]},
            "known_bugs": {
                "type": "array",
                "items": strict_object(
                    {
                        "changed_file": {"type": "string"},
                        "changed_lines": {"type": "string"},
                        "bug_category": {"type": "string", "enum": [c.value for c in BugCategory]},
                    }
                ),
            },
            "rationale": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "string"}},
            "confidence": {"type": "number"},
        }
    ),
)


def label_record(record: DatasetRecord, llm: LLM, labeler: str, fetch_issues: bool = True) -> Label:
    repo = Repo(Path(record.repo))
    brief = build_brief(record, repo, fetch_issues)
    out = llm.run_tool_loop(LABEL_STAGE, SYSTEM, brief, _tools(record, repo), TERMINAL)
    conf = float(out.get("confidence", 0.0))
    try:
        label = Label(
            pr_id=record.pr_id,
            verdict=out.get("verdict", "unsure"),
            known_bugs=out.get("known_bugs", []),
            rationale=str(out.get("rationale", "")),
            evidence=[str(e) for e in out.get("evidence", [])],
            confidence=min(max(conf, 0.0), 1.0),
            labeler=labeler,
        )
    except ValidationError as e:
        return _unsure(record, labeler, f"model output failed validation: {e}")
    problems = check_consistency(label, record)
    if problems:
        return _unsure(
            record,
            labeler,
            "inconsistent label: " + "; ".join(problems) + f". Model said: {label.rationale}",
        )
    return label


def _unsure(record: DatasetRecord, labeler: str, why: str) -> Label:
    return Label(
        pr_id=record.pr_id,
        verdict=LabelVerdict.UNSURE,
        rationale=why[:4000],
        confidence=0.0,
        labeler=labeler,
    )


@dataclass
class LabelRunStats:
    labelled: int = 0
    failed: int = 0
    skipped: int = 0


def label_records(
    records: list[DatasetRecord],
    make_llm: Callable[[], LLM],
    out_path: Path,
    labeler: str,
    *,
    workers: int = 4,
    fetch_issues: bool = True,
    on_done: Callable[[Label | None, DatasetRecord, str], None] | None = None,
) -> tuple[LabelRunStats, list[dict[str, Any]]]:
    """Label records concurrently, appending each label to out_path as it finishes.

    Records already present in out_path are skipped, so an interrupted run resumes.
    """
    from areview.evaluation.labels import load_labels

    done = set(load_labels(out_path)) if out_path.exists() else set()
    todo = [r for r in records if r.pr_id not in done]
    stats = LabelRunStats(skipped=len(records) - len(todo))
    usage: list[dict[str, Any]] = []
    out_path.parent.mkdir(parents=True, exist_ok=True)

    def work(rec: DatasetRecord) -> tuple[DatasetRecord, Label | None, str, dict[str, Any]]:
        llm = make_llm()  # fresh budget per record
        try:
            label = label_record(rec, llm, labeler, fetch_issues)
            return rec, label, "", llm.usage_summary()
        except LLMError as e:
            return rec, None, f"{type(e).__name__}: {e}", llm.usage_summary()

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool, out_path.open("a") as fh:
        futures = [pool.submit(work, r) for r in todo]
        for fut in as_completed(futures):
            rec, label, err, use = fut.result()
            usage.append({"pr_id": rec.pr_id, **use})
            if label is None:
                stats.failed += 1
            else:
                stats.labelled += 1
                fh.write(label.model_dump_json() + "\n")
                fh.flush()
            if on_done:
                on_done(label, rec, err)
    return stats, usage


def agreement(a: dict[str, Label], b: dict[str, Label]) -> dict[str, Any]:
    """Compare two label sets on shared records: verdict agreement and location overlap."""
    from areview.schema.bugs import parse_line_range, ranges_overlap

    shared = sorted(set(a) & set(b))
    same_verdict = 0
    bug_both = 0
    loc_match = 0
    rows = []
    for pr in shared:
        x, y = a[pr], b[pr]
        sv = x.verdict == y.verdict
        same_verdict += sv
        lm = None
        if x.verdict is LabelVerdict.BUG and y.verdict is LabelVerdict.BUG:
            bug_both += 1
            lm = any(
                p.changed_file == q.changed_file
                and ranges_overlap(
                    parse_line_range(p.changed_lines), parse_line_range(q.changed_lines)
                )
                for p in x.known_bugs
                for q in y.known_bugs
            )
            loc_match += lm
        rows.append(
            {"pr_id": pr, "a": x.verdict.value, "b": y.verdict.value, "location_overlap": lm}
        )
    return {
        "shared": len(shared),
        "verdict_agreement": same_verdict / len(shared) if shared else None,
        "both_bug": bug_both,
        "location_agreement": loc_match / bug_both if bug_both else None,
        "rows": rows,
    }

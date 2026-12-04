"""The privileged poster (plan §6.1; spec D2, D5, D9, D13, D14).

It is the only component that writes to GitHub. It never approves (one
COMMENT review per round) and never applies a fix: `diff_fix_suggestion` is
shown as a fenced diff, not as a GitHub suggestion block.

Order of operations for a complete review:
1. Re-check the PR head; if it moved, post nothing (status "skipped").
2. Run the pre-post filters (Phase 5's comment filter plugs in here).
3. Split bugs into inline comments (lines inside a diff hunk at head) and
   findings listed in the review body.
4. Live: post one COMMENT review, then record ledger rows with both GitHub IDs.
   Shadow: post a neutral check run describing what would have been posted.
An `Incomplete` result becomes a neutral "review incomplete: <reason>" check
run, never an empty review.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from areview.agent.review import ReviewRun
from areview.github import convergence
from areview.github.client import GitHub, PostedComment, ReviewComment
from areview.impact.git import GitError, Repo
from areview.schema.bugs import Bug
from areview.schema.ledger import Disposition, LedgerEntry, Verdict, finding_id
from areview.schema.result import Complete, Incomplete
from areview.store import Store

PrePostFilter = Callable[[str, list[Bug]], list[Bug]]

RETHINK_NOTE = (
    "**areview:** this PR has been through several review rounds. Rather than more "
    "line-level findings, consider stepping back and rethinking the approach (or splitting "
    "the change). No further findings will be posted on this PR."
)

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_BLAME_HEADER = re.compile(r"^([a-f0-9]{40}|[a-f0-9]{64}) \d+ \d+(?: \d+)?$", re.MULTILINE)


@dataclass
class PostOutcome:
    status: str  # "posted" | "shadow" | "skipped" | "incomplete" | "clean"
    review_id: int | None = None
    inline: list[PostedComment] = field(default_factory=list)
    in_body: list[Bug] = field(default_factory=list)
    dropped: list[Bug] = field(default_factory=list)  # removed by pre-post filters
    check_run_id: int | None = None


@dataclass
class CommentPlan:
    inline: list[tuple[Bug, ReviewComment]]
    in_body: list[Bug]


def commentable_ranges(repo: Path, base: str, head: str) -> dict[str, list[tuple[int, int]]]:
    """Head-side line ranges of each diff hunk (with 3 lines of context), per file.

    Uses the merge base like GitHub's PR diff, so comments land on lines GitHub
    accepts even when the base branch has moved on."""
    text = Repo(repo).git("diff", "-U3", "--no-color", "--no-ext-diff", "-M", f"{base}...{head}")
    out: dict[str, list[tuple[int, int]]] = {}
    path: str | None = None
    for line in text.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            path = target[2:] if target.startswith("b/") else None
        elif path is not None and (m := _HUNK.match(line)):
            start, count = int(m.group(1)), int(m.group(2) or "1")
            if count > 0:
                out.setdefault(path, []).append((start, start + count - 1))
    return out


def plan_comments(bugs: Sequence[Bug], ranges: dict[str, list[tuple[int, int]]]) -> CommentPlan:
    inline: list[tuple[Bug, ReviewComment]] = []
    in_body: list[Bug] = []
    for bug in bugs:
        start, end = bug.line_range
        hunks = ranges.get(bug.changed_file, [])
        if any(a <= start and end <= b for a, b in hunks):
            rc = ReviewComment(
                path=bug.changed_file,
                line=end,
                body=render_comment(bug),
                start_line=start if start < end else None,
            )
            inline.append((bug, rc))
        else:
            in_body.append(bug)
    return CommentPlan(inline, in_body)


def _preexisting(repo: Repo, base: str, head: str, entry: LedgerEntry) -> bool:
    if entry.source == "tester" or not entry.evidence.strip():
        return False
    start, end = entry.bug.line_range
    try:
        blame = repo.git(
            "blame",
            "--line-porcelain",
            "--root",
            "-L",
            f"{start},{end}",
            head,
            "--",
            entry.bug.changed_file,
        )
    except GitError:
        return False
    origins = _BLAME_HEADER.findall(blame)
    return len(origins) == end - start + 1 and all(
        repo.is_ancestor(origin, base) for origin in set(origins)
    )


def render_comment(bug: Bug) -> str:
    return (
        f"**{bug.summary}** (`{bug.bug_category.value}`)\n\n"
        f"{bug.comment}\n\n"
        "<details><summary>Suggested fix (not applied)</summary>\n\n"
        f"{bug.diff_fix_suggestion.strip()}\n\n"
        "</details>"
    )


def render_body(plan: CommentPlan, round_: int) -> str:
    n = len(plan.inline) + len(plan.in_body)
    lines = [f"**areview** found {n} likely bug(s) (round {round_})."]
    if plan.in_body:
        lines.append("\nThese findings are on lines outside the diff, so they are listed here:\n")
        for bug in plan.in_body:
            lines.append(f"---\n`{bug.changed_file}:{bug.changed_lines}` {render_comment(bug)}\n")
    return "\n".join(lines)


def render_summary(plan: CommentPlan) -> str:
    rows = [
        f"- `{b.changed_file}:{b.changed_lines}` ({b.bug_category.value}): {b.summary}"
        + ("" if inline else " _(outside the diff; review body)_")
        for b, inline in [(b, True) for b, _ in plan.inline] + [(b, False) for b in plan.in_body]
    ]
    return "\n".join(rows) or "No findings."


class Poster:
    def __init__(
        self,
        github: GitHub,
        store: Store,
        shadow: bool = True,
        check_name: str = "areview",
        filters: Sequence[PrePostFilter] = (),
    ) -> None:
        self.github = github
        self.store = store
        self.shadow = shadow
        self.check_name = check_name
        self.filters = list(filters)

    # --- entry points -------------------------------------------------------------

    def post(
        self, repo: str, pr: int, base: str, head: str, round_: int, run: ReviewRun, checkout: Path
    ) -> PostOutcome:
        current = str(self.github.get_pull(repo, pr)["head"]["sha"])
        if current != head:
            self.store.record_review(
                repo, pr, round_, base, head, "skipped", run.result.to_json(), run.usage
            )
            return PostOutcome("skipped")
        if isinstance(run.result, Incomplete):
            check = self.incomplete(repo, head, run.result.reason.value, run.result.detail)
            review_id = self.store.record_review(
                repo, pr, round_, base, head, "incomplete", run.result.to_json(), run.usage
            )
            return PostOutcome("incomplete", review_id=review_id, check_run_id=check)
        assert isinstance(run.result, Complete)

        findings = run.result.report.bugs
        checkout_repo = Repo(checkout)
        backlog = {
            entry.bug
            for entry in run.ledger
            if entry.bug in findings
            and entry.disposition is Disposition.POSTED
            and entry.verdict in {Verdict.CONFIRMED, Verdict.DETERMINISTIC}
            and _preexisting(checkout_repo, base, head, entry)
        }
        if backlog:
            run = replace(
                run,
                ledger=[
                    entry.model_copy(
                        update={
                            "disposition": Disposition.DROPPED_OUTSIDE_DIFF,
                            "verdict_reason": _why(entry, "all blamed lines predate the PR"),
                        }
                    )
                    if entry.bug in backlog and entry.disposition is Disposition.POSTED
                    else entry
                    for entry in run.ledger
                ],
            )
        bugs, dropped = self._filter(repo, [bug for bug in findings if bug not in backlog])
        plan = plan_comments(bugs, commentable_ranges(checkout, base, head))
        entries = _entries_by_bug(run)

        if not bugs:
            title = "No PR findings to post" if findings else "No bugs found"
            check = self._check(
                repo, head, title, f"Round {round_}: no findings to post on this PR."
            )
            review_id = self.store.record_review(
                repo, pr, round_, base, head, "complete", run.result.to_json(), run.usage
            )
            self._record_rest(repo, pr, review_id, head, run, entries, dropped)
            return PostOutcome("clean", review_id, dropped=list(dropped), check_run_id=check)

        if self.shadow:
            check = self._check(
                repo,
                head,
                f"Shadow: {len(bugs)} finding(s) would be posted",
                render_summary(plan),
                text=render_body(plan, round_)
                + "".join(f"\n---\n{rc.body}\n" for _, rc in plan.inline),
            )
            review_id = self.store.record_review(
                repo, pr, round_, base, head, "complete", run.result.to_json(), run.usage
            )
            for bug in bugs:
                entry = entries.get(bug) or _synthetic(bug, head)
                entry = entry.model_copy(
                    update={"verdict_reason": _why(entry, "shadow: not posted")}
                )
                self.store.record_finding(repo, pr, review_id, entry)
            self._record_rest(repo, pr, review_id, head, run, entries, dropped)
            return PostOutcome("shadow", review_id, [], plan.in_body, list(dropped), check)

        posted = self.github.create_review(
            repo, pr, head, render_body(plan, round_), [rc for _, rc in plan.inline]
        )
        # GitHub confirmed the review: only now do ledger rows exist (D13).
        review_id = self.store.record_review(
            repo, pr, round_, base, head, "complete", run.result.to_json(), run.usage, posted=True
        )
        unmatched = list(posted)
        for bug, rc in plan.inline:
            entry = entries.get(bug) or _synthetic(bug, head)
            pc = _match(unmatched, rc)
            if pc is None:
                entry = entry.model_copy(
                    update={
                        "disposition": Disposition.HELD,
                        "verdict_reason": _why(entry, "inline comment not confirmed by GitHub"),
                    }
                )
                self.store.record_finding(repo, pr, review_id, entry)
                continue
            entry = entry.model_copy(
                update={"github_comment_id": pc.id, "github_node_id": pc.node_id}
            )
            self.store.record_finding(
                repo, pr, review_id, entry, comment_id=pc.id, node_id=pc.node_id
            )
        for bug in plan.in_body:
            entry = entries.get(bug) or _synthetic(bug, head)
            entry = entry.model_copy(
                update={"verdict_reason": _why(entry, "listed in review body (outside diff)")}
            )
            self.store.record_finding(repo, pr, review_id, entry)
        self._record_rest(repo, pr, review_id, head, run, entries, dropped)
        check = self._check(repo, head, f"{len(bugs)} finding(s) posted", render_summary(plan))
        return PostOutcome("posted", review_id, posted, plan.in_body, list(dropped), check)

    def incomplete(self, repo: str, head: str, reason: str, detail: str = "") -> int:
        return self.github.create_check_run(
            repo,
            head,
            self.check_name,
            "neutral",
            f"review incomplete: {reason}",
            "The review did not finish, so no findings were posted. This is not a clean result."
            + (f"\n\n{detail[:2000]}" if detail else ""),
        )

    def post_rethink(self, repo: str, pr: int, head: str) -> bool:
        """Post the one-time "reconsider the approach" note (D11). Returns True if posted now."""
        if convergence.rethink_posted(self.store, repo, pr):
            return False
        if self.shadow:
            self._check(
                repo, head, "Shadow: would post a 'rethink the approach' note", RETHINK_NOTE
            )
            convergence.record_note(self.store, repo, pr, head, None, None, time.time())
        else:
            c = self.github.create_issue_comment(repo, pr, RETHINK_NOTE)
            convergence.record_note(self.store, repo, pr, head, c.id, c.node_id, time.time())
        return True

    # --- helpers -----------------------------------------------------------------

    def _check(self, repo: str, head: str, title: str, summary: str, text: str = "") -> int:
        return self.github.create_check_run(
            repo, head, self.check_name, "neutral", title, summary, text=text
        )

    def _filter(self, repo: str, bugs: list[Bug]) -> tuple[list[Bug], dict[Bug, str]]:
        """Apply pre-post filters in order; return kept bugs and {dropped bug: filter name}."""
        dropped: dict[Bug, str] = {}
        for f in self.filters:
            kept = f(repo, list(bugs))
            name = getattr(f, "__name__", type(f).__name__)
            dropped.update({b: name for b in bugs if b not in kept})
            bugs = [b for b in bugs if b in kept]
        return bugs, dropped

    def _record_rest(
        self,
        repo: str,
        pr: int,
        review_id: int,
        head: str,
        run: ReviewRun,
        entries: dict[Bug, LedgerEntry],
        dropped: dict[Bug, str],
    ) -> None:
        """Ledger rows for findings the pipeline or a pre-post filter did not post."""
        for bug, name in dropped.items():
            entry = entries.get(bug) or _synthetic(bug, head)
            reason = f"pre-post filter: {name}"
            entry = entry.model_copy(
                update={
                    "disposition": Disposition.DROPPED_DUPLICATE,
                    "verdict_reason": _why(entry, reason),
                }
            )
            self.store.record_finding(repo, pr, review_id, entry)
        for e in run.ledger:
            if e.disposition is not Disposition.POSTED:
                self.store.record_finding(repo, pr, review_id, e)


def _entries_by_bug(run: ReviewRun) -> dict[Bug, LedgerEntry]:
    return {e.bug: e for e in run.ledger if e.disposition is Disposition.POSTED}


def _synthetic(bug: Bug, head: str) -> LedgerEntry:
    """Ledger entry for a bug the runner reported without one (should not happen)."""
    return LedgerEntry(
        finding_id=finding_id(bug.changed_file, "", bug.bug_category.value),
        head_sha=head,
        source="unknown",
        bug=bug,
        verdict=Verdict.UNCERTAIN,
        verdict_reason="no ledger entry from the runner",
        disposition=Disposition.POSTED,
    )


def _why(entry: LedgerEntry, note: str) -> str:
    return f"{entry.verdict_reason}; {note}" if entry.verdict_reason else note


def _match(posted: list[PostedComment], rc: ReviewComment) -> PostedComment | None:
    for i, pc in enumerate(posted):
        if pc.path == rc.path and pc.line == rc.line and pc.body.strip() == rc.body.strip():
            return posted.pop(i)
    return None

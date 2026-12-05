"""Recurring findings -> lint-rule or review.md proposals (plan §7, D9).

A weekly job groups posted findings in a repo by (bug_category, normalised
summary) across PRs. Groups seen on at least `min_prs` PRs become Markdown
proposals for a human to act on. Nothing here edits files.

Groups mostly labelled wrong or doesnt_matter are left to the comment filter
(D4) rather than proposed as rules.
"""

from __future__ import annotations

import re
import time
from collections import defaultdict
from dataclasses import dataclass, field

from areview.schema.bugs import BugCategory
from areview.schema.ledger import Outcome
from areview.store import FindingRow, Store

# Categories a static check can usually catch once the pattern is known.
LINTABLE = frozenset(
    {
        BugCategory.CONTRACT_MISMATCH,
        BugCategory.MISSING_CALLER_UPDATE,
        BugCategory.UNHANDLED_ERROR_PATH,
    }
)

_CODE = re.compile(r"`[^`]*`")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_NUMBER = re.compile(r"\b\d+\b")
_PUNCT = re.compile(r"[^a-z<> ]+")
_SPACE = re.compile(r"\s+")


def normalise_summary(summary: str) -> str:
    """Drop identifiers, literals, and numbers so the same defect class groups together."""
    s = summary.lower()
    s = _CODE.sub(" <x> ", s)
    s = _QUOTED.sub(" <s> ", s)
    s = _NUMBER.sub(" <n> ", s)
    s = _PUNCT.sub(" ", s)
    return _SPACE.sub(" ", s).strip()


@dataclass
class Group:
    category: BugCategory
    key: str
    findings: list[FindingRow] = field(default_factory=list)

    @property
    def prs(self) -> list[int]:
        return sorted({f.pr for f in self.findings})

    @property
    def rejected_share(self) -> float:
        labelled = [f for f in self.findings if f.outcome]
        bad = {Outcome.WRONG.value, Outcome.DOESNT_MATTER.value}
        return sum(f.outcome in bad for f in labelled) / len(labelled) if labelled else 0.0


def find_groups(
    store: Store, repo: str, *, min_prs: int = 3, days: int = 90, now: float | None = None
) -> list[Group]:
    since = (time.time() if now is None else now) - days * 86400
    groups: dict[tuple[BugCategory, str], Group] = {}
    for f in store.findings_for(repo):
        if f.comment_id is None or (f.posted_at or 0) < since:
            continue
        bug = f.entry.bug
        key = (bug.bug_category, normalise_summary(bug.summary))
        groups.setdefault(key, Group(*key)).findings.append(f)
    out = [g for g in groups.values() if len(g.prs) >= min_prs and g.rejected_share <= 0.5]
    return sorted(out, key=lambda g: (-len(g.prs), g.category.value, g.key))


def proposals_markdown(repo: str, groups: list[Group]) -> str:
    lines = [f"# Recurring findings in {repo}", ""]
    if not groups:
        lines.append("No finding recurred on enough PRs this period.")
        return "\n".join(lines) + "\n"
    lines.append(
        "Proposals only; nothing was changed. Each group recurred across PRs. Fix it at the "
        "source with a lint rule or a `review.md` entry, then close the group."
    )
    for i, g in enumerate(groups, 1):
        example = g.findings[-1].entry.bug
        files = sorted({f.entry.bug.changed_file for f in g.findings})
        outcomes: dict[str, int] = defaultdict(int)
        for f in g.findings:
            outcomes[f.outcome or "unlabelled"] += 1
        kind = "lint rule" if g.category in LINTABLE else "review.md gotcha"
        lines += [
            "",
            f"## {i}. {g.category.value}: {example.summary}",
            "",
            f"- Seen on {len(g.prs)} PRs ({', '.join(f'#{n}' for n in g.prs)}), "
            f"{len(g.findings)} findings",
            f"- Files: {', '.join(f'`{p}`' for p in files[:10])}",
            f"- Outcomes: {', '.join(f'{k} {v}' for k, v in sorted(outcomes.items()))}",
            f"- Proposed: {kind}",
            "",
        ]
        if kind == "lint rule":
            lines += [
                f"Add a lint or static check that flags this {g.category.value} pattern in "
                "changed code, so it fails CI instead of reaching review.",
            ]
        else:
            lines += [
                "Proposed `review.md` entry:",
                "",
                "```markdown",
                f"- **{g.category.value}**: {example.summary} "
                f"(recurred on {len(g.prs)} PRs; see #{g.prs[-1]})",
                "```",
            ]
        lines += ["", "Latest comment:", "", "> " + example.comment.replace("\n", "\n> ")]
    return "\n".join(lines) + "\n"

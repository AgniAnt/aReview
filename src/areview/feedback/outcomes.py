"""Outcome labels for posted findings (spec D9).

Each posted finding gets one of fixed / wrong / intentional / doesnt_matter.
A deterministic first pass reads the addressed flag, human reactions, and
human replies in the comment's thread; replies the rules don't settle go to
the cheap model through the strict-terminal-tool protocol. Reply text is
untrusted (D5) and reaches the model only through `wrap`.

Labels written here carry `outcome_source` "addressed", "rule", or "model".
Any other source (e.g. "human") is a human label and is never overwritten.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from areview.context.untrusted import UNTRUSTED_PREAMBLE, wrap
from areview.github.client import GitHub
from areview.llm.base import LLM, LLMError, StageConfig, Tier, ToolSpec, strict_object
from areview.schema.ledger import Outcome
from areview.store import FindingRow, Store

log = logging.getLogger(__name__)

MACHINE_SOURCES = frozenset({"addressed", "rule", "model"})

_RULES: list[tuple[Outcome, re.Pattern[str]]] = [
    (
        Outcome.WRONG,
        re.compile(
            r"\b(false[ -]positive|not a bug|isn'?t a bug|not an issue|isn'?t an issue|"
            r"you'?re wrong|the (comment|bot|review) is wrong)\b"
        ),
    ),
    (
        Outcome.INTENTIONAL,
        re.compile(r"\b(intended|intentional(ly)?|by design|on purpose|deliberate(ly)?)\b"),
    ),
    (
        Outcome.DOESNT_MATTER,
        re.compile(
            r"\b(won'?t fix|wontfix|nit|doesn'?t matter|does not matter|not important|"
            r"don'?t care|out of scope)\b"
        ),
    ),
]

STAGE = StageConfig(name="label_outcome", tier=Tier.CHEAP, effort=None, max_turns=2)

SYSTEM = (
    "You label how a developer responded to an automated code review comment. Choose exactly "
    "one label: fixed (they agree and fixed or will fix it), wrong (the comment is incorrect "
    "or a false positive), intentional (the behaviour is deliberate), doesnt_matter (it may be "
    "true but they will not act on it), or unclear (the replies do not say). Call submit_outcome "
    "once.\n\n" + UNTRUSTED_PREAMBLE
)

TERMINAL = ToolSpec(
    name="submit_outcome",
    description="Submit the label for this review comment.",
    parameters=strict_object(
        {
            "outcome": {"type": "string", "enum": [*(o.value for o in Outcome), "unclear"]},
            "reason": {"type": "string", "description": "One short sentence"},
        }
    ),
)


@dataclass(frozen=True)
class Signals:
    addressed: bool
    replies: list[str]  # human replies in the finding's thread, oldest first
    thumbs_down: bool


@dataclass(frozen=True)
class Label:
    row_id: int
    outcome: Outcome | None
    source: str | None  # "addressed" | "rule" | "model" | None (unsettled)
    note: str = ""


def rule_label(sig: Signals) -> Outcome | None:
    """Deterministic pass. None when signals are absent or conflict (the model decides)."""
    if sig.addressed:
        return Outcome.FIXED
    found: set[Outcome] = set()
    if sig.thumbs_down:
        found.add(Outcome.WRONG)
    for text in sig.replies:
        norm = text.lower().replace("’", "'")
        for outcome, rx in _RULES:
            if rx.search(norm):
                found.add(outcome)
    return found.pop() if len(found) == 1 else None


def model_label(llm: LLM, finding: FindingRow, replies: list[str]) -> tuple[Outcome | None, str]:
    bug = finding.entry.bug
    thread = "\n\n".join(wrap("pr-reply", r) for r in replies)
    user = (
        "Review comment:\n"
        + wrap("finding", f"{bug.changed_file}:{bug.changed_lines} {bug.summary}")
        + f"\n\nDeveloper replies:\n{thread}"
    )
    try:
        out = llm.run_tool_loop(STAGE, SYSTEM, user, [], TERMINAL)
    except LLMError as e:
        log.warning("outcome model failed for finding %s: %s", finding.id, e)
        return None, f"model error: {e}"
    value = str(out.get("outcome", "unclear"))
    reason = str(out.get("reason", ""))
    try:
        return Outcome(value), reason
    except ValueError:
        return None, reason


def collect_signals(
    github: GitHub, repo: str, pr: int, findings: list[FindingRow]
) -> dict[int, Signals]:
    """Gather replies (via `in_reply_to_id`) and reactions for each posted finding."""
    comments = github.list_review_comments(repo, pr)
    replies: dict[int, list[str]] = {}
    for c in sorted(comments, key=lambda c: (str(c.get("created_at", "")), int(c["id"]))):
        parent = c.get("in_reply_to_id")
        if parent is not None and _is_human(c.get("user")):
            replies.setdefault(int(parent), []).append(str(c.get("body") or ""))
    out: dict[int, Signals] = {}
    for f in findings:
        if f.comment_id is None:
            continue
        reactions = github.comment_reactions(repo, f.comment_id)
        down = any(r.get("content") == "-1" and _is_human(r.get("user")) for r in reactions)
        out[f.id] = Signals(
            addressed=f.addressed_at is not None,
            replies=replies.get(f.comment_id, []),
            thumbs_down=down,
        )
    return out


def label_pr(
    store: Store, github: GitHub, repo: str, pr: int, llm: LLM | None = None
) -> list[Label]:
    """Label every posted finding of a PR; never overwrite a human-set outcome."""
    findings = [f for f in store.findings_for(repo, pr) if f.comment_id is not None]
    sources = _outcome_sources(store, [f.id for f in findings])
    signals = collect_signals(github, repo, pr, findings)
    labels: list[Label] = []
    for f in findings:
        current_source = sources.get(f.id)
        if f.outcome is not None and current_source not in MACHINE_SOURCES:
            labels.append(Label(f.id, None, None, "human label kept"))
            continue
        sig = signals[f.id]
        outcome = rule_label(sig)
        source: str | None = None
        note = ""
        if outcome is not None:
            source = "addressed" if sig.addressed else "rule"
        elif sig.replies and llm is not None:
            outcome, note = model_label(llm, f, sig.replies)
            source = "model" if outcome is not None else None
        if outcome is not None and (outcome.value, source) != (f.outcome, current_source):
            store.update_finding(f.id, outcome=outcome.value, outcome_source=source)
        labels.append(Label(f.id, outcome, source, note))
    return labels


def _outcome_sources(store: Store, row_ids: list[int]) -> dict[int, str | None]:
    if not row_ids:
        return {}
    marks = ",".join("?" for _ in row_ids)
    rows = store.query(
        f"SELECT id, outcome_source FROM findings WHERE id IN ({marks})", tuple(row_ids)
    )
    return {int(r["id"]): r["outcome_source"] for r in rows}


def _is_human(user: Any) -> bool:
    if not isinstance(user, dict):
        return False
    return user.get("type") != "Bot" and not str(user.get("login", "")).endswith("[bot]")

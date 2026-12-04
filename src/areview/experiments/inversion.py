"""Author-model detection and reviewer-family choice (D12, Q30).

The A/B experiment compares (a) a reviewer from the author's own family with a
fresh context and a different prompt against (b) a reviewer from a different
family. These pure functions tell which family wrote a change and pick the
reviewer for setup (b).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from areview.impact.git import Repo

# Branch prefixes agents use by default (greptile-research.md G17).
DEFAULT_BRANCH_PREFIXES: dict[str, str] = {
    "codex/": "openai",
    "cursor/": "cursor",
    "claude/": "anthropic",
    "copilot/": "copilot",
    "devin/": "devin",
}

# Ordered: the first pattern found in a trailer's name or email wins.
DEFAULT_TRAILER_FAMILIES: list[tuple[str, str]] = [
    ("copilot", "copilot"),
    ("cursor", "cursor"),
    ("devin", "devin"),
    ("claude", "anthropic"),
    ("anthropic", "anthropic"),
    ("codex", "openai"),
    ("chatgpt", "openai"),
    ("gpt", "openai"),
    ("openai", "openai"),
    ("gemini", "google"),
    ("jules", "google"),
]

_TRAILER = re.compile(r"co-authored-by\s*:\s*(.+)", re.IGNORECASE)
_TRAILER_LINE = re.compile(r"[A-Za-z0-9-]+\s*:\s*\S.*")


@dataclass(frozen=True)
class AuthorSignal:
    family: str
    source: str  # "trailer" | "branch"
    evidence: str


def trailer_signals(
    message: str, families: Sequence[tuple[str, str]] = DEFAULT_TRAILER_FAMILIES
) -> list[AuthorSignal]:
    out: list[AuthorSignal] = []
    # Git trailers sit in the final block, separated from the body by a blank line.
    block = re.split(r"\n[ \t]*\n", message.strip())[-1].splitlines()
    if not all(_TRAILER_LINE.fullmatch(line) for line in block):
        return []
    for line in block:
        m = _TRAILER.fullmatch(line)
        if m is None:
            continue
        trailer = m.group(1)
        low = trailer.lower()
        for pattern, family in families:
            if re.search(rf"(?<![a-z]){re.escape(pattern.lower())}(?![a-z])", low):
                out.append(AuthorSignal(family, "trailer", f"Co-Authored-By: {trailer}"))
                break
    return out


def branch_signal(
    branch: str | None, prefixes: dict[str, str] | None = None
) -> AuthorSignal | None:
    if not branch:
        return None
    name = branch.removeprefix("refs/heads/")
    name = name.split(":", 1)[-1]  # "owner:branch" as GitHub shows forks
    if prefixes is None:
        prefixes = DEFAULT_BRANCH_PREFIXES
    for prefix in sorted(prefixes, key=len, reverse=True):
        if name.lower().startswith(prefix.lower()):
            return AuthorSignal(prefixes[prefix], "branch", f"branch {name}")
    return None


def detect(
    messages: Iterable[str],
    branch: str | None = None,
    prefixes: dict[str, str] | None = None,
    families: Sequence[tuple[str, str]] = DEFAULT_TRAILER_FAMILIES,
) -> list[AuthorSignal]:
    """All author-model signals, one per family (first evidence kept)."""
    signals = [s for msg in messages for s in trailer_signals(msg, families)]
    b = branch_signal(branch, prefixes)
    if b:
        signals.append(b)
    seen: dict[str, AuthorSignal] = {}
    for s in signals:
        seen.setdefault(s.family, s)
    return list(seen.values())


def commit_messages(repo: Repo, rev: str, base: str | None = None) -> list[str]:
    """Messages of `base..rev`, or of `rev` alone when no base is given."""
    head = repo.resolve(rev)
    spec = [f"{repo.resolve(base)}..{head}"] if base else ["-1", head]
    out = repo.git("log", "--format=%B%x00", *spec)
    return [m.strip() for m in out.split("\x00") if m.strip()]


def pick_reviewer_family(author_families: Iterable[str], configured: Sequence[str]) -> str | None:
    """First configured reviewer family that did not author the change; None if every
    configured family co-authored it."""
    authors = {f.lower() for f in author_families}
    return next((f for f in configured if f.lower() not in authors), None)

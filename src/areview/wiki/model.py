"""Wiki records (spec §2.4): one entry per (repo, path, symbol) and its history.

`symbol` is the module-local qualified name (`Cart.total`); the empty string is
the file-level entry. History items (past bugs, reverts, incidents) are kept in
their own table and attached to entries on read, so a crawl never erases them.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

FILE = ""  # symbol key of the file-level entry


class HistoryKind(StrEnum):
    BUG = "bug"  # a confirmed bug from a fix-derived record
    REVERT = "revert"  # a confirmed bug from a reverted change
    INCIDENT = "incident"  # a production incident record


class PurposeSource(StrEnum):
    MODEL = "model"
    FALLBACK = "fallback"


@dataclass(frozen=True)
class HistoryItem:
    repo: str
    path: str
    symbol: str  # FILE when the record names only the file
    kind: HistoryKind
    ref: str  # stable source id (dataset pr_id, incident id); dedupes re-ingestion
    title: str
    date: str = ""  # ISO date when known
    description: str = ""
    link: str = ""
    category: str = ""  # bug category when labelled

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["kind"] = self.kind.value
        return d


GOTCHA_MAX = 200


def gotcha(item: HistoryItem) -> str:
    """One short rule: `in <path> (<symbol>): <what broke before>`."""
    where = f"{item.path} ({item.symbol})" if item.symbol else item.path
    what = " ".join(item.title.split()) or item.kind.value
    if item.category:
        what = f"{what} [{item.category}]"
    line = f"in {where}: {what}"
    return line if len(line) <= GOTCHA_MAX else line[: GOTCHA_MAX - 3] + "..."


@dataclass
class WikiEntry:
    repo: str
    path: str
    symbol: str
    kind: str  # function | method | class | file
    purpose: str
    purpose_source: PurposeSource
    callees: list[str]  # full names this symbol calls (resolved only)
    callers: list[str]  # full names of the definitions that call it
    in_degree: int  # distinct callers; trunk-ness
    source_commit: str
    updated_at: float
    start_line: int = 0
    end_line: int = 0
    history: list[HistoryItem] = field(default_factory=list)  # filled on read
    gotchas: list[str] = field(default_factory=list)  # filled on read

    @property
    def purpose_key(self) -> str:
        return f"{self.path}::{self.symbol or '<file>'}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "path": self.path,
            "symbol": self.symbol or "<file>",
            "kind": self.kind,
            "purpose": self.purpose,
            "purpose_source": self.purpose_source.value,
            "lines": f"{self.start_line}-{self.end_line}" if self.end_line else "",
            "callees": self.callees,
            "callers": self.callers,
            "in_degree": self.in_degree,
            "source_commit": self.source_commit,
            "updated_at": self.updated_at,
            "past_bugs": [h.to_dict() for h in self.history if h.kind is HistoryKind.BUG],
            "reverts": [h.to_dict() for h in self.history if h.kind is HistoryKind.REVERT],
            "incidents": [h.to_dict() for h in self.history if h.kind is HistoryKind.INCIDENT],
            "gotchas": self.gotchas,
        }

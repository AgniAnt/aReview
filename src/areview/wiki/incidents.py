"""Revert, fix, and incident ingestion (plan §9; spec §2.4, D10).

Sources:
- eval dataset records with source `revert` or `fix` whose label a person
  confirmed as a bug (`areview.evaluation.labels`). Each labelled location
  becomes a past bug (fix) or revert on the enclosing symbol at the buggy commit.
- an incidents JSONL file, one object per line:

      {"id": "INC-12", "title": "...", "date": "2026-03-01",
       "paths": ["app/cart.py"], "symbols": ["app/cart.py::Cart.total", "apply_discount"],
       "description": "...", "link": "https://...", "repo": "owner/name"}

  `symbols` entries are `path::qualname`, or a bare qualname matched against
  the wiki entries of the listed paths. A path with no matched symbol gets a
  file-level record. `id` defaults to a hash of title and date; `repo` defaults
  to the ingest's repo name.

Each recorded item yields a gotcha, a short rule "in <path>: <what broke
before>". `review_md` renders them as path-scoped `review.md` sections (D10)
that feed the `known-incident-pattern` category.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.labels import Label, apply_labels
from areview.impact.git import Repo
from areview.impact.pyast import collect_definitions, innermost, parse
from areview.schema.bugs import parse_line_range
from areview.wiki.model import FILE, HistoryItem, HistoryKind, gotcha
from areview.wiki.store import MAX_GOTCHAS_PER_PATH, WikiStore

MAX_DESCRIPTION = 1000


class IncidentRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = ""
    title: str
    date: str = ""
    paths: list[str] = Field(default_factory=list)
    symbols: list[str] = Field(default_factory=list)
    description: str = ""
    link: str = ""
    repo: str = ""

    def ref(self) -> str:
        if self.id:
            return self.id
        return "inc-" + hashlib.sha256(f"{self.title}|{self.date}".encode()).hexdigest()[:12]


def load_incidents(path: Path) -> list[IncidentRecord]:
    out: list[IncidentRecord] = []
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if line.strip():
            try:
                out.append(IncidentRecord.model_validate_json(line))
            except ValueError as e:
                raise ValueError(f"{path}:{n}: {e}") from e
    return out


@dataclass
class IngestStats:
    records_used: int = 0
    incidents_used: int = 0
    items: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


def repo_key(record: DatasetRecord) -> str:
    """Default wiki repo name for a dataset record: its checkout's directory name."""
    return Path(record.repo).name


def history_from_records(
    records: list[DatasetRecord],
    labels: dict[str, Label],
    name: str | None = None,
    stats: IngestStats | None = None,
) -> list[HistoryItem]:
    """Past bugs and reverts from confirmed labels; unconfirmed or not-a-bug labels are skipped."""
    stats = stats or IngestStats()
    candidates = [r for r in records if r.source in ("revert", "fix")]
    items: list[HistoryItem] = []
    for rec in apply_labels(candidates, labels):
        if rec.source not in ("revert", "fix") or not rec.audited or not rec.known_bugs:
            continue  # not_bug labels turn the record into a known-clean case
        stats.records_used += 1
        label: dict[str, Any] = rec.meta.get("label", {})
        kind = HistoryKind.REVERT if rec.source == "revert" else HistoryKind.BUG
        title = str(rec.meta.get("reverted_subject") or rec.reason or rec.pr_id)
        link = next((e for e in label.get("evidence", []) if str(e).startswith("http")), "")
        for bug in rec.known_bugs:
            items.append(
                HistoryItem(
                    repo=name or repo_key(rec),
                    path=bug.changed_file,
                    symbol=_enclosing(rec, bug.changed_file, bug.changed_lines, stats),
                    kind=kind,
                    ref=rec.pr_id,
                    title=title,
                    date=str(rec.meta.get("date", "")),
                    description=str(label.get("rationale", ""))[:MAX_DESCRIPTION],
                    link=str(link),
                    category=bug.bug_category,
                )
            )
    return items


def _enclosing(rec: DatasetRecord, path: str, lines: str, stats: IngestStats) -> str:
    """Symbol enclosing the labelled lines at the buggy commit, or FILE when unknown."""
    try:
        src = Repo(Path(rec.repo)).show(rec.head_ref, path)
        if src is None:
            return FILE
        start, _ = parse_line_range(lines)
        d = innermost(collect_definitions(parse(src, path), path), start)
    except (OSError, SyntaxError, ValueError) as e:
        stats.warnings.append(f"{rec.pr_id}: cannot resolve symbol in {path}: {e}")
        return FILE
    return d.qualname if d else FILE


def history_from_incidents(
    incidents: list[IncidentRecord],
    wiki: WikiStore,
    name: str,
    stats: IngestStats | None = None,
) -> list[HistoryItem]:
    stats = stats or IngestStats()
    items: list[HistoryItem] = []
    for inc in incidents:
        if not inc.paths:
            stats.warnings.append(f"{inc.ref()}: no paths; not attached")
            continue
        stats.incidents_used += 1
        repo = inc.repo or name
        explicit: dict[str, list[str]] = defaultdict(list)
        bare: list[str] = []
        for s in inc.symbols:
            if "::" in s:
                p, sym = s.split("::", 1)
                explicit[p].append(sym)
            else:
                bare.append(s)
        for path in dict.fromkeys([*inc.paths, *explicit]):
            known = set(wiki.symbols(repo, path))
            syms = list(dict.fromkeys([*explicit.get(path, []), *(s for s in bare if s in known)]))
            for sym in syms or [FILE]:
                items.append(
                    HistoryItem(
                        repo=repo,
                        path=path,
                        symbol=sym,
                        kind=HistoryKind.INCIDENT,
                        ref=inc.ref(),
                        title=inc.title,
                        date=inc.date,
                        description=inc.description[:MAX_DESCRIPTION],
                        link=inc.link,
                    )
                )
    return items


def ingest(
    wiki: WikiStore,
    *,
    records: list[DatasetRecord] | None = None,
    labels: dict[str, Label] | None = None,
    incidents: list[IncidentRecord] | None = None,
    name: str | None = None,
) -> IngestStats:
    """Attach confirmed bugs, reverts, and incidents to wiki paths and symbols.

    `name` is the wiki repo key; records default to their checkout's directory
    name. Incidents need a name, from `name` or their own `repo` field.
    """
    stats = IngestStats()
    items = history_from_records(records or [], labels or {}, name, stats)
    if incidents:
        items += history_from_incidents(incidents, wiki, name or "", stats)
    stats.items = wiki.add_history(items)
    return stats


def derive_gotchas(items: list[HistoryItem]) -> dict[str, list[str]]:
    """Per-path gotcha rules, newest first, deduplicated, capped per path."""
    by_path: dict[str, list[str]] = defaultdict(list)
    for h in sorted(items, key=lambda h: (h.date, h.ref), reverse=True):
        rule = gotcha(h)
        if rule not in by_path[h.path] and len(by_path[h.path]) < MAX_GOTCHAS_PER_PATH:
            by_path[h.path].append(rule)
    return dict(by_path)


def review_md(gotchas: dict[str, list[str]]) -> str:
    """Render gotchas as path-scoped `review.md` sections (see `areview.context.review_md`)."""
    parts = [
        f"## Gotchas: {path} <!-- paths: {path} -->\n" + "\n".join(f"- {g}" for g in rules)
        for path, rules in sorted(gotchas.items())
        if rules
    ]
    return "\n\n".join(parts)

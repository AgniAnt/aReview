"""Prepare a dataset for the wiki-on/off experiment (plan §9, Q21).

Each record gets its own wiki built from its base commit, so the wiki variant never
sees the change under review. History is attached only if it was knowable then:
- incidents listed in the record's own `meta.incidents` (synthetic records);
- confirmed bug labels on other train-split records of the same checkout whose head
  commit is an ancestor of this record's base.
Unconfirmed labels are never ingested. Summaries come from docstrings and signatures;
no model is called.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.labels import Label
from areview.impact.git import Repo
from areview.store import Store
from areview.wiki.crawl import Crawler
from areview.wiki.incidents import IncidentRecord, ingest
from areview.wiki.store import WikiStore


@dataclass
class Prepared:
    records: list[DatasetRecord] = field(default_factory=list)
    entries: int = 0
    history_items: int = 0
    records_with_history: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "records": len(self.records),
            "wiki_entries": self.entries,
            "history_items": self.history_items,
            "records_with_history": self.records_with_history,
            "warnings": self.warnings,
        }


def prepare(
    records: list[DatasetRecord], db: Path, labels: dict[str, Label] | None = None
) -> Prepared:
    if db.exists():
        raise ValueError(f"{db} exists; wiki data for an experiment is built fresh")
    wiki = WikiStore(Store(db))
    out = Prepared()
    for record in records:
        repo = Repo(Path(record.repo))
        key = record.pr_id
        out.entries += Crawler(wiki).crawl(repo, key, record.base_ref).entries
        earlier = [
            other
            for other in records
            if other.pr_id != record.pr_id
            and other.split == "train"
            and other.repo == record.repo
            and repo.is_ancestor(other.head_ref, record.base_ref)
        ]
        incidents = [IncidentRecord.model_validate(i) for i in record.meta.get("incidents", [])]
        stats = ingest(wiki, records=earlier, labels=labels or {}, incidents=incidents, name=key)
        out.history_items += stats.items
        out.records_with_history += bool(stats.items)
        out.warnings += stats.warnings
        copy = DatasetRecord.from_dict(record.to_dict())
        copy.meta = {**copy.meta, "wiki_key": key}
        out.records.append(copy)
    return out


def write(records: list[DatasetRecord], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records))

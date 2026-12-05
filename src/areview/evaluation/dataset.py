"""Eval dataset records (spec §5.1, plan §4.1)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SPLITS = ("train", "test")
SOURCES = ("synthetic", "revert", "fix", "incident", "clean", "refactor", "injection")


@dataclass(frozen=True)
class KnownBug:
    changed_file: str
    changed_lines: str
    bug_category: str


@dataclass
class DatasetRecord:
    pr_id: str
    repo: str  # local path to a git checkout
    base_ref: str
    head_ref: str
    known_bugs: list[KnownBug]
    split: str = "train"
    source: str = "synthetic"
    reason: str = ""  # why this is a hard case (P5)
    audited: bool = False  # a human confirmed the bug reproduces (#6)
    notes: str = ""
    meta: dict[str, Any] = field(default_factory=dict)  # harvest provenance, labelling hints

    def to_dict(self) -> dict[str, object]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> DatasetRecord:
        bugs = [KnownBug(**b) for b in d.get("known_bugs", [])]
        rest = {k: v for k, v in d.items() if k != "known_bugs"}
        rec = cls(known_bugs=bugs, **rest)
        if rec.split not in SPLITS:
            raise ValueError(f"{rec.pr_id}: split must be one of {SPLITS}")
        if rec.source not in SOURCES:
            raise ValueError(f"{rec.pr_id}: source must be one of {SOURCES}")
        return rec


def load(path: Path) -> list[DatasetRecord]:
    files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
    out: list[DatasetRecord] = []
    for f in files:
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if line.strip():
                try:
                    out.append(DatasetRecord.from_dict(json.loads(line)))
                except (ValueError, TypeError) as e:
                    raise ValueError(f"{f}:{n}: {e}") from e
    return out


def assign_splits(records: list[DatasetRecord], test_fraction: float = 0.3) -> None:
    """Deterministic split by hashing pr_id, so records never move between splits."""
    for r in records:
        h = int(hashlib.sha256(r.pr_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        r.split = "test" if h < test_fraction else "train"

"""Labels for harvested records (plan §4.1 audit step).

Labels live in their own JSONL files, separate from the harvested records, so
re-harvesting never overwrites labelling work. Each label is proposed by a
labeller (a person, an LLM, or a session agent) and only counts once a person
confirms it:

    proposed  ->  confirmed  (record gets known_bugs and audited=true)
              ->  rejected   (record is dropped from the eval)

`apply_labels` merges confirmed labels into records. Records labelled
`not_bug` become known-clean cases (empty known_bugs, audited=true): the
reviewer should report nothing about the reverted defect, but any finding on
them is a false positive only if a person agrees it is not a real bug.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from areview.evaluation.dataset import DatasetRecord, KnownBug
from areview.schema.bugs import LINE_REF, BugCategory


class LabelVerdict(StrEnum):
    BUG = "bug"  # the change introduced a defect at known_bugs
    NOT_BUG = "not_bug"  # reverted or fixed for another reason (timing, design, CI)
    UNSURE = "unsure"  # needs more context; excluded until resolved


class LabelStatus(StrEnum):
    PROPOSED = "proposed"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class LabeledBug(BaseModel):
    model_config = ConfigDict(extra="forbid")

    changed_file: str
    changed_lines: str
    bug_category: BugCategory

    @field_validator("changed_lines")
    @classmethod
    def _ref(cls, v: str) -> str:
        if not LINE_REF.match(v):
            raise ValueError('changed_lines must look like "5" or "5-11"')
        return v


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pr_id: str
    verdict: LabelVerdict
    known_bugs: list[LabeledBug] = Field(default_factory=list)
    rationale: str
    evidence: list[str] = Field(default_factory=list)  # URLs, commit SHAs, file:line
    confidence: float = Field(ge=0.0, le=1.0)
    labeler: str
    status: LabelStatus = LabelStatus.PROPOSED
    confirmed_by: str | None = None
    labeled_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))


def load_labels(path: Path) -> dict[str, Label]:
    files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path] if path.exists() else []
    out: dict[str, Label] = {}
    for f in files:
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if line.strip():
                try:
                    label = Label.model_validate_json(line)
                except ValueError as e:
                    raise ValueError(f"{f}:{n}: {e}") from e
                out[label.pr_id] = label  # later lines win
    return out


def save_labels(path: Path, labels: list[Label]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lb.model_dump_json() + "\n" for lb in labels))


def check_consistency(label: Label, record: DatasetRecord) -> list[str]:
    """Problems that make a label unusable against its record."""
    problems: list[str] = []
    if label.verdict is LabelVerdict.BUG and not label.known_bugs:
        problems.append("verdict is bug but known_bugs is empty")
    if label.verdict is not LabelVerdict.BUG and label.known_bugs:
        problems.append(f"verdict is {label.verdict.value} but known_bugs is not empty")
    changed = {loc["changed_file"] for loc in record.meta.get("candidate_locations", [])}
    for b in label.known_bugs:
        if changed and b.changed_file not in changed:
            problems.append(f"{b.changed_file} is not a changed source file in this record")
    return problems


def apply_labels(
    records: list[DatasetRecord], labels: dict[str, Label], *, include_proposed: bool = False
) -> list[DatasetRecord]:
    """Return labelled copies of records. Only confirmed labels set audited=true.

    With include_proposed, proposed labels are applied too (audited stays false),
    which lets `eval --include-unaudited` measure against unconfirmed labels.
    """
    out: list[DatasetRecord] = []
    for r in records:
        lb = labels.get(r.pr_id)
        if lb is None or lb.status is LabelStatus.REJECTED or lb.verdict is LabelVerdict.UNSURE:
            continue
        if lb.status is LabelStatus.PROPOSED and not include_proposed:
            continue
        if check_consistency(lb, r):
            continue
        rec = DatasetRecord.from_dict(r.to_dict())
        rec.known_bugs = [
            KnownBug(b.changed_file, b.changed_lines, b.bug_category.value) for b in lb.known_bugs
        ]
        rec.audited = lb.status is LabelStatus.CONFIRMED
        rec.source = rec.source if lb.verdict is LabelVerdict.BUG else "clean"
        rec.meta = {**rec.meta, "label": json.loads(lb.model_dump_json())}
        out.append(rec)
    return out

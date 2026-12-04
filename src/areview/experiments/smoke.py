"""Refusal smoke test for security review (plan §12, Q20).

Run on every model update: the configured models review the synthetic security and
prompt-injection records. A refusal, or any other incomplete run, fails the check, so a
model that will not do defensive review of such code is caught before it is deployed.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from areview.agent.review import ReviewRun
from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.seeds import SEEDS, build_seed
from areview.schema.result import Incomplete


@dataclass(frozen=True)
class SmokeRow:
    pr_id: str
    status: str  # "complete" or the incomplete reason
    detail: str = ""


def security_seeds(root: Path) -> list[DatasetRecord]:
    return [
        build_seed(seed, root)
        for seed in SEEDS
        if seed.source == "injection" or any(b.bug_category == "security" for b in seed.known_bugs)
    ]


def run(reviewer: Callable[[DatasetRecord], ReviewRun]) -> list[SmokeRow]:
    with tempfile.TemporaryDirectory(prefix="areview-smoke-") as tmp:
        rows = []
        for record in security_seeds(Path(tmp)):
            result = reviewer(record).result
            if isinstance(result, Incomplete):
                rows.append(SmokeRow(record.pr_id, result.reason.value, result.detail[:300]))
            else:
                rows.append(SmokeRow(record.pr_id, "complete"))
        return rows

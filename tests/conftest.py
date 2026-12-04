from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.seeds import SEEDS, Seed, build_seed
from areview.impact.git import Repo

MakeRepo = Callable[[dict[str, str], dict[str, str]], tuple[Repo, str, str]]


@pytest.fixture
def make_repo(tmp_path: Path) -> MakeRepo:
    counter = iter(range(10_000))

    def _make(base: dict[str, str], head: dict[str, str]) -> tuple[Repo, str, str]:
        rec = build_seed(Seed(name=f"r{next(counter)}", base=base, head=head), tmp_path)
        return Repo(Path(rec.repo)), rec.base_ref, rec.head_ref

    return _make


@pytest.fixture(scope="session")
def seed_records(tmp_path_factory: pytest.TempPathFactory) -> dict[str, DatasetRecord]:
    root = tmp_path_factory.mktemp("seeds")
    return {s.name: build_seed(s, root) for s in SEEDS}

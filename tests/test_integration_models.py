"""Model, Batch, and experiment paths over HTTP with the real `openai` SDK.

The service is the scripted double in `tests/fake_services.py`: these tests prove the
requests and parsing, and say nothing about model quality.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from areview.cli import main
from areview.evaluation import dataset as ds
from areview.evaluation.seeds import SEEDS, build_all
from areview.feedback.embed import OpenAIEmbedder, cosine
from areview.schema.bugs import Bug, BugCategory
from areview.schema.ledger import Disposition, LedgerEntry, Verdict
from areview.store import Store
from tests import fake_services as fakes
from tests.conftest import MakeRepo

VARIANTS = Path(__file__).resolve().parents[1] / "eval" / "variants"


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Iterator[fakes.ModelState]:
    state = fakes.ModelState()
    with fakes.serve(fakes.create_model_app(state)) as url:
        for name in (
            "OPENAI_API_KEY",
            "OPENAI_BASE_URL",
            "AREVIEW_PRICES",
            "AREVIEW_FALLBACK_MODEL",
        ):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("AREVIEW_BASE_URL", f"{url}/v1")
        monkeypatch.setenv("AREVIEW_API_KEY", "scripted-key")
        monkeypatch.setenv("AREVIEW_CHEAP_MODEL", "scripted-cheap")
        monkeypatch.setenv("AREVIEW_FRONTIER_MODEL", "scripted-frontier")
        yield state


def test_wiki_on_off_runs_end_to_end(
    model: fakes.ModelState, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build_all(tmp_path / "seeds")
    prepared = tmp_path / "ab" / "dataset.jsonl"
    db = tmp_path / "ab" / "wiki.db"
    source = str(tmp_path / "seeds" / "dataset.jsonl")
    args = ["experiments", "prepare-wiki", "--dataset", source, "--wiki-db", str(db)]
    assert main([*args, "--out", str(prepared)]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["records"] == len(SEEDS) and stats["wiki_entries"] > len(SEEDS)
    assert stats["history_items"] >= 1  # the incident seed
    assert all(r.meta["wiki_key"] == r.pr_id for r in ds.load(prepared))
    assert main([*args, "--out", str(prepared)]) == 2  # never reuses stale wiki data
    capsys.readouterr()

    out = tmp_path / "ab" / "result"
    compare = ["experiments", "compare", "--dataset", str(prepared), "--runs", "1"]
    compare += ["--variant", str(VARIANTS / "agent.toml")]
    compare += ["--variant", str(VARIANTS / "agent-wiki.toml")]
    assert main([*compare, "--wiki-db", str(db), "--out", str(out)]) == 0
    result = json.loads((out / "comparison.json").read_text())
    assert result["verdicts"]["agent-wiki"]["keep"] is False  # a scripted model gains nothing
    asked = [
        m
        for request in model.requests
        for m in request["body"]["messages"]
        if m["role"] == "tool" and "wiki:" in m["content"]
    ]
    assert asked and all('<untrusted source="wiki:' in m["content"] for m in asked)


@pytest.mark.parametrize(("frontier", "rc"), [("scripted-frontier", 0), ("scripted-refuse", 1)])
def test_refusal_smoke(
    model: fakes.ModelState,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    frontier: str,
    rc: int,
) -> None:
    monkeypatch.setenv("AREVIEW_FRONTIER_MODEL", frontier)
    args = ["experiments", "refusal-smoke", "--variant", str(VARIANTS / "agent.toml")]
    assert main(args) == rc
    out = capsys.readouterr().out
    assert out.strip().endswith(f"{0 if rc else 4}/4 security and injection records reviewed")
    assert ("refusal" in out) is bool(rc)


def test_effort_sweep_and_panel(
    model: fakes.ModelState, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build_all(tmp_path / "seeds")
    dataset = str(tmp_path / "seeds" / "dataset.jsonl")
    sweep = ["experiments", "sweep", "--dataset", dataset, "--runs", "1", "--levels", "low,high"]
    sweep += ["--variant", str(VARIANTS / "agent.toml"), "--state", str(tmp_path / "sweep.json")]
    assert main(sweep) == 0
    efforts = {r["body"].get("reasoning_effort") for r in model.requests}
    assert {"low", "high"} <= efforts
    assert main(sweep) == 0 and "models unchanged" in capsys.readouterr().out


def test_wiki_batch_over_http(
    model: fakes.ModelState, make_repo: MakeRepo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _, _ = make_repo(
        {"m.py": "def f():\n    return 1\n"}, {"m.py": "def f():\n    return 2\n"}
    )
    db = ["wiki", "--db", str(tmp_path / "w.db")]
    where = ["--repo", str(repo.path), "--name", "o/r"]
    assert main([*db, "crawl", *where]) == 0
    capsys.readouterr()
    assert main([*db, "batch-submit", *where]) == 0
    batch = json.loads(capsys.readouterr().out)
    assert batch["requests"] == 1 and batch["symbols"] == 2
    assert main([*db, "batch-apply", "--id", batch["batch_id"]]) == 0
    applied = json.loads(capsys.readouterr().out)
    assert (applied["status"], applied["applied"]) == ("completed", 2)


def test_nightly_batch_over_http(
    model: fakes.ModelState, make_repo: MakeRepo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = "def f(a):\n    return 1 / a\n"
    repo, base, head = make_repo({"m.py": source}, {"other.py": "X = 1\n"})
    store = Store(tmp_path / "ledger.db")
    entry = LedgerEntry(
        finding_id="abc",
        head_sha=head,
        source="analyze",
        bug=Bug(
            changed_file="m.py",
            changed_lines="2",
            bug_category=BugCategory.LOGIC_ERROR,
            summary="Division by zero",
            comment="f(0) raises.",
            diff_fix_suggestion="```diff\n```",
        ),
        verdict=Verdict.CONFIRMED,
        evidence="m.py:2",
        disposition=Disposition.DROPPED_OUTSIDE_DIFF,
    )
    review = store.record_review("o/r", 1, 1, base, head, "complete", "{}")
    store.record_finding("o/r", 1, review, entry)
    args = ["experiments", "nightly", "--repo", "o/r", "--store", str(tmp_path / "ledger.db")]
    args += ["--checkout", str(repo.path)]
    assert main([*args, "--batch-submit", "scripted-batch"]) == 0
    batch_id = capsys.readouterr().out.split("batch_id=")[1].split()[0]
    assert main([*args, "--batch-id", batch_id, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "status=completed confirmed=1" in out and "would_file=1" in out


def test_embeddings_over_http(model: fakes.ModelState, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    embedder = OpenAIEmbedder(
        "scripted-embed", base_url=os.environ["AREVIEW_BASE_URL"], api_key="scripted-key"
    )
    a, b, c = embedder.embed(["cart total is wrong", "cart total is wrong", "unrelated words here"])
    assert cosine(a, b) == pytest.approx(1.0) and cosine(a, c) < 0.9

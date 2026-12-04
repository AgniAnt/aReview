from __future__ import annotations

from pathlib import Path

import pytest

from areview.agent.render import candidate_to_bug
from areview.evaluation.dataset import DatasetRecord
from areview.impact.diff import parse_diff
from areview.impact.git import Repo
from areview.impact.pipeline import run_impact
from areview.schema.bugs import BugCategory
from tests.conftest import MakeRepo


def _impact(rec: DatasetRecord):  # type: ignore[no-untyped-def]
    repo = Repo(Path(rec.repo))
    return repo, run_impact(repo, rec.base_ref, rec.head_ref)


def test_spec_example(seed_records: dict[str, DatasetRecord]) -> None:
    repo, rep = _impact(seed_records["contract-added-param"])
    d = rep.to_dict()
    assert d["changed_symbols"][0]["qualname"] == "calculate_discount"
    assert d["changed_symbols"][0]["change"] == "modified"
    [cand] = rep.candidates
    assert cand.category is BugCategory.CONTRACT_MISMATCH
    [fc] = cand.failing_calls
    assert (fc.site.file, fc.site.line, fc.site.in_diff) == ("checkout.py", 5, False)
    bug = candidate_to_bug(repo, rep, cand)
    assert (bug.changed_file, bug.changed_lines) == ("calculator.py", "5")
    assert "checkout.py:5" in bug.comment
    assert "outside the diff" in bug.comment


def test_removed_function(seed_records: dict[str, DatasetRecord]) -> None:
    _, rep = _impact(seed_records["removed-function-still-called"])
    [cand] = rep.candidates
    assert cand.category is BugCategory.MISSING_CALLER_UPDATE
    assert cand.failing_calls[0].site.file == "views.py"


def test_self_method_keyword(seed_records: dict[str, DatasetRecord]) -> None:
    _, rep = _impact(seed_records["method-renamed-keyword"])
    [cand] = rep.candidates
    assert "unexpected keyword argument 'default'" in cand.failing_calls[0].reason


def test_clean_seeds_have_no_candidates(seed_records: dict[str, DatasetRecord]) -> None:
    for name in ("clean-param-with-default", "clean-callers-updated", "unhandled-env-parse"):
        _, rep = _impact(seed_records[name])
        assert rep.candidates == [], name


def test_top_of_file_deletion_is_not_a_removed_file() -> None:
    diff = "diff --git a/u.py b/u.py\n--- a/u.py\n+++ b/u.py\n@@ -1,2 +0,0 @@\n-x = 1\n-y = 2\n"
    [fc] = parse_diff(diff)
    assert fc.path == "u.py" and not fc.is_removed


def test_aliases_relative_imports_and_constructors(make_repo: MakeRepo) -> None:
    base = {
        "pkg/__init__.py": "",
        "pkg/core.py": (
            "class Client:\n"
            "    def __init__(self, url):\n"
            "        self.url = url\n"
            "\n"
            "    @classmethod\n"
            "    def make(cls, url):\n"
            "        return cls(url)\n"
            "\n"
            "\n"
            "def helper(a):\n"
            "    return a\n"
        ),
        "pkg/use.py": (
            "from .core import Client, helper as h\n"
            "from . import core\n"
            "\n"
            "\n"
            "def go():\n"
            "    c = Client('u')\n"
            "    h(1)\n"
            "    core.helper(2)\n"
            "    return Client.make('u')\n"
        ),
    }
    head = {
        "pkg/core.py": (
            "class Client:\n"
            "    def __init__(self, url, token):\n"
            "        self.url = url\n"
            "\n"
            "    @classmethod\n"
            "    def make(cls, url, region):\n"
            "        return cls(url, None)\n"
            "\n"
            "\n"
            "def helper(a, b):\n"
            "    return a\n"
        ),
    }
    repo, b, h = make_repo(base, head)
    rep = run_impact(repo, b, h)
    failing = {
        (c.symbol.qualname, fc.site.file, fc.site.line)
        for c in rep.candidates
        for fc in c.failing_calls
    }
    assert ("Client.__init__", "pkg/use.py", 6) in failing
    assert ("helper", "pkg/use.py", 7) in failing
    assert ("helper", "pkg/use.py", 8) in failing
    assert ("Client.make", "pkg/use.py", 9) in failing
    # cls(url, None) inside make is updated and must not be flagged.
    assert not any(f[1] == "pkg/core.py" for f in failing)


def test_unknown_bindings_are_not_candidates(make_repo: MakeRepo) -> None:
    base = {
        "m.py": "import functools\n\n\ndef dec(f):\n    return f\n\n\n@dec\ndef g(a):\n    return a\n\n\ndef f(a):\n    return a\n",
        "u.py": "from m import f, g\n\nARGS = (1,)\nf(*ARGS)\ng(1)\n",
    }
    head = {
        "m.py": "import functools\n\n\ndef dec(f):\n    return f\n\n\n@dec\ndef g(a, b):\n    return a\n\n\ndef f(a, b):\n    return a\n",
    }
    repo, b, h = make_repo(base, head)
    rep = run_impact(repo, b, h)
    assert rep.candidates == []
    reasons = sorted(r for _, r in rep.unknown_bindings)
    assert any("*args" in r for r in reasons)
    assert any("decorated with dec" in r for r in reasons)


def test_parse_error_is_reported(make_repo: MakeRepo) -> None:
    repo, b, h = make_repo(
        {"x.py": "def f():\n    return 1\n"}, {"x.py": "def f(:\n    return 1\n"}
    )
    rep = run_impact(repo, b, h)
    assert rep.to_dict()["parse_errors"][0]["file"] == "x.py"


def test_unparseable_file_in_diff_is_skipped_not_fatal() -> None:
    diff = (
        "diff --git a/doc.pdf b/doc.pdf\n--- a/doc.pdf\n+++ b/doc.pdf\n@@ -1 +1,2 @@\n"
        "-%PDF-1.4\n+%PDF-1.5\n<</Metadata 2 0 R>>\n"
        "diff --git a/u.py b/u.py\n--- a/u.py\n+++ b/u.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
    )
    pdf, py = parse_diff(diff)
    assert pdf.path == "doc.pdf" and not pdf.head_lines
    assert py.path == "u.py" and py.head_lines == {1}


def test_batched_blob_reads_match_single_reads(make_repo: MakeRepo) -> None:
    files = {
        "plain.py": "X = 1\n",
        "no newline.py": "Y = 2",
        "crlf.py": "a = 1\r\nb = 2\r\n",
        "empty_dir/inner.py": "\n",
        "unicode_é.py": "S = 'é'\n",
        "last.py": "Z = 3\n",
    }
    repo, base, head = make_repo(files, {"plain.py": "X = 2\n"})
    (repo.path / "latin1.py").write_bytes(b"s = '\xe9'\n")
    repo.git("add", "latin1.py")
    repo.git(
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "l",
    )
    latest = repo.resolve("HEAD")
    names = [*files, "latin1.py", "missing file.py", "empty_dir"]
    batched, single = Repo(repo.path), Repo(repo.path)
    batched.preload(latest, names)
    cached = set(batched._blob_cache)
    assert {path for _, path in cached} == {*files, "latin1.py"}
    for path in names:
        assert batched.show(latest, path) == single.show(latest, path), path


BASE_CLASS = "class Node:\n    def collect(self, path, strict=True):\n        return path\n"
SUB_BEFORE = (
    "from nodes import Node\n\n\nclass Session(Node):\n"
    "    def collect(self, path, strict=True):\n        return path\n\n"
    "    def run(self):\n        return self.collect('a', strict=False)\n"
)
SUB_AFTER = (
    "from nodes import Node\n\n\nclass Session(Node):\n"
    "    def run(self):\n        return self.collect('a', strict=False)\n"
)


def _removal(
    make_repo: MakeRepo, base: dict[str, str], head: dict[str, str]
) -> tuple[list[str], int]:
    repo, before, after = make_repo(base, head)
    report = run_impact(repo, before, after)
    broken = [fc.reason for c in report.candidates for fc in c.failing_calls]
    return broken, len(report.unknown_bindings)


def test_method_moved_to_a_base_class_is_not_a_missing_caller(make_repo: MakeRepo) -> None:
    """Regression: a method pulled up into a base class was reported as removed."""
    files = {"nodes.py": BASE_CLASS, "main.py": SUB_BEFORE}
    assert _removal(make_repo, files, {"main.py": SUB_AFTER}) == ([], 0)


def test_inherited_method_with_another_signature_still_fails(make_repo: MakeRepo) -> None:
    files = {"nodes.py": "class Node:\n    def collect(self, path):\n        return path\n"}
    broken, _ = _removal(make_repo, {**files, "main.py": SUB_BEFORE}, {"main.py": SUB_AFTER})
    [reason] = broken
    assert reason.startswith("now reaches inherited 'Node.collect'")


@pytest.mark.parametrize(
    "files",
    [
        # a base outside the project
        {"main.py": SUB_BEFORE.replace("from nodes import Node", "from vendor import Node")},
        # assigned as an attribute instead
        {"nodes.py": "class Node:\n    collect = print\n", "main.py": SUB_BEFORE},
        # a template method that only a subclass implements
        {
            "nodes.py": "class Node:\n    pass\n",
            "main.py": SUB_BEFORE,
            "leaf.py": "from main import Session\n\n\nclass Leaf(Session):\n"
            "    def collect(self, path, strict=True):\n        return path\n",
        },
    ],
)
def test_removal_that_cannot_be_followed_is_unknown(
    make_repo: MakeRepo, files: dict[str, str]
) -> None:
    after = files["main.py"].replace(
        "    def collect(self, path, strict=True):\n        return path\n\n", ""
    )
    assert _removal(make_repo, files, {"main.py": after}) == ([], 1)


@pytest.mark.parametrize("bases", ["", "(object)", "(Node)"])
def test_method_that_nothing_provides_is_still_reported(make_repo: MakeRepo, bases: str) -> None:
    before = SUB_BEFORE.replace("class Session(Node):", f"class Session{bases}:")
    after = SUB_AFTER.replace("class Session(Node):", f"class Session{bases}:")
    files = {"nodes.py": "class Node:\n    pass\n", "main.py": before}
    broken, unknown = _removal(make_repo, files, {"main.py": after})
    assert broken == ["calls removed 'Session.collect'"] and unknown == 0

from __future__ import annotations

from pathlib import Path

from areview.feedback.addressed import detect_addressed, is_addressed
from areview.store import Store
from tests.test_feedback_support import REPO, GitRepo, bug, post

BASE = "".join(f"line{i}\n" for i in range(1, 11))  # line1..line10


def _setup(tmp_path: Path, lines: str = "4-5", file: str = "a.py") -> tuple[GitRepo, Store, str]:
    g = GitRepo(tmp_path)
    head = g.commit({file: BASE})
    store = Store(":memory:")
    post(store, bug(file=file, lines=lines), head=head, comment_id=11)
    return g, store, head


def _edit(text: str, n: int, new: str) -> str:
    lines = text.splitlines(keepends=True)
    lines[n - 1] = new + "\n"
    return "".join(lines)


def test_addressed_when_flagged_lines_edited(tmp_path: Path) -> None:
    g, store, _ = _setup(tmp_path)
    new = g.commit({"a.py": _edit(BASE, 5, "fixed5")})
    res = detect_addressed(store, g.repo, REPO, 1, new, now=123.0)
    assert [r.addressed for r in res] == [True]
    assert store.findings_for(REPO, 1)[0].addressed_at == 123.0


def test_not_addressed_when_edit_is_elsewhere(tmp_path: Path) -> None:
    g, store, _ = _setup(tmp_path)
    new = g.commit({"a.py": _edit(BASE, 9, "other"), "b.py": "x\n"})
    res = detect_addressed(store, g.repo, REPO, 1, new)
    assert [r.addressed for r in res] == [False]
    assert res[0].reason == "file changed elsewhere"
    assert store.findings_for(REPO, 1)[0].addressed_at is None


def test_line_numbers_are_read_at_the_finding_head(tmp_path: Path) -> None:
    # Inserting lines above shifts the flagged lines down; editing the shifted copy still counts.
    g, store, _ = _setup(tmp_path)
    shifted = "new0\nnew1\n" + BASE
    new = g.commit({"a.py": _edit(shifted, 6, "fixed4")})  # old line 4 is now line 6
    assert detect_addressed(store, g.repo, REPO, 1, new)[0].addressed


def test_insertion_inside_range_counts(tmp_path: Path) -> None:
    g, store, _ = _setup(tmp_path)
    lines = BASE.splitlines(keepends=True)
    new = g.commit({"a.py": "".join([*lines[:4], "guard\n", *lines[4:]])})  # between 4 and 5
    assert detect_addressed(store, g.repo, REPO, 1, new)[0].addressed


def test_follows_renames(tmp_path: Path) -> None:
    g, store, _ = _setup(tmp_path)
    renamed = g.commit(renames={"a.py": "pkg_a.py"})
    assert not detect_addressed(store, g.repo, REPO, 1, renamed)[0].addressed
    new = g.commit({"pkg_a.py": _edit(BASE, 4, "fixed4")})
    res = detect_addressed(store, g.repo, REPO, 1, new)
    assert res[0].addressed and "pkg_a.py" in res[0].reason


def test_file_deleted_counts(tmp_path: Path) -> None:
    g, store, _ = _setup(tmp_path)
    new = g.commit({"a.py": None, "keep.py": "k\n"})
    assert detect_addressed(store, g.repo, REPO, 1, new)[0].addressed


def test_never_addressed_by_its_own_head_or_an_earlier_commit(tmp_path: Path) -> None:
    g = GitRepo(tmp_path)
    first = g.commit({"a.py": "zero\n" * 10})
    head = g.commit({"a.py": BASE})  # the head changed lines 4-5 relative to `first`
    store = Store(":memory:")
    post(store, bug(lines="4-5"), head=head, comment_id=11)
    finding = store.findings_for(REPO, 1)[0]
    assert not is_addressed(g.repo, finding, head).addressed
    assert not is_addressed(g.repo, finding, first).addressed
    assert detect_addressed(store, g.repo, REPO, 1, head)[0].addressed is False


def test_skips_unposted_and_already_addressed(tmp_path: Path) -> None:
    g, store, head = _setup(tmp_path)
    post(store, bug(lines="4"), head=head, posted=False)
    new = g.commit({"a.py": _edit(BASE, 4, "x")})
    assert len(detect_addressed(store, g.repo, REPO, 1, new, now=1.0)) == 1
    newer = g.commit({"a.py": _edit(BASE, 4, "y")})
    assert detect_addressed(store, g.repo, REPO, 1, newer) == []
    assert store.findings_for(REPO, 1)[0].addressed_at == 1.0


def test_missing_commit_is_not_addressed(tmp_path: Path) -> None:
    g = GitRepo(tmp_path)
    g.commit({"a.py": BASE})
    store = Store(":memory:")
    post(store, bug(lines="4"), head="0" * 40, comment_id=11)
    res = detect_addressed(store, g.repo, REPO, 1, g.commit({"a.py": "x\n"}))
    assert not res[0].addressed and res[0].reason.startswith("git error")

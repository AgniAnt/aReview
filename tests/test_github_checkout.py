from __future__ import annotations

import base64
import os
import subprocess
from pathlib import Path

import pytest

from areview.github import checkout as co
from areview.github.checkout import CheckoutError, GitCheckout, LocalCheckout
from areview.impact.git import Repo
from tests.conftest import MakeRepo

TOKEN = "ghs_secretTOKEN123"


def _remote(make_repo: MakeRepo) -> tuple[Path, str, str]:
    repo, base, head = make_repo({"a.py": "X = 1\n"}, {"a.py": "X = 2\n"})
    subprocess.run(
        ["git", "-C", str(repo.path), "update-ref", "refs/pull/1/head", head], check=True
    )
    return repo.path, base, head


def test_local_checkout(tmp_path: Path) -> None:
    lc = LocalCheckout(tmp_path)
    assert lc.prepare("o/r", 1, "a", "b", None) == tmp_path
    lc.release(tmp_path)
    assert tmp_path.exists()


def test_git_checkout_fetches_and_is_read_only(make_repo: MakeRepo, tmp_path: Path) -> None:
    remote, base, head = _remote(make_repo)
    calls: list[int] = []

    def token_for(iid: int) -> str:
        calls.append(iid)
        return TOKEN

    gc = GitCheckout(tmp_path / "cache", token_for=token_for, remote_url=str(remote))
    path = gc.prepare("o/r", 1, base, head, 7)
    assert calls == [7]
    repo = Repo(path)
    assert repo.resolve("HEAD") == head
    assert repo.show(base, "a.py") == "X = 1\n"
    assert (path / "a.py").read_text() == "X = 2\n"
    assert not os.access(path / "a.py", os.W_OK)
    assert not os.access(path, os.W_OK)
    assert repo.git("remote").strip() == ""  # no remote, so no URL or credential to reuse
    assert not (path / ".git/objects/info/alternates").exists()

    # The token is never written to disk, in the mirror or the checkout.
    for root in (tmp_path / "cache",):
        for p in root.rglob("*"):
            if p.is_file() and not p.is_symlink():
                data = p.read_bytes()
                assert TOKEN.encode() not in data
                assert base64.b64encode(f"x-access-token:{TOKEN}".encode()) not in data

    # A second run reuses the mirror without fetching (both commits are present).
    gc2 = GitCheckout(tmp_path / "cache", token_for=token_for, remote_url="/nonexistent")
    path2 = gc2.prepare("o/r", 1, base, head, 7)
    assert path2 != path

    gc.release(path)
    gc.release(path2)
    assert not path.exists() and not path2.exists()


def test_release_refuses_foreign_paths(tmp_path: Path) -> None:
    gc = GitCheckout(tmp_path / "cache")
    with pytest.raises(CheckoutError):
        gc.release(tmp_path)


def test_missing_commit_and_error_is_scrubbed(make_repo: MakeRepo, tmp_path: Path) -> None:
    remote, base, _ = _remote(make_repo)
    gc = GitCheckout(tmp_path / "cache", token_for=lambda _: TOKEN, remote_url=str(remote))
    with pytest.raises(CheckoutError) as ei:
        gc.prepare("o/r", 1, base, "0" * 40, 7)
    assert TOKEN not in str(ei.value)


def test_token_only_in_env_scoped_to_github() -> None:
    env = co._env(TOKEN, "https://github.com/o/r.git")
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    expected = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    assert env["GIT_CONFIG_VALUE_0"] == f"AUTHORIZATION: basic {expected}"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert "GIT_CONFIG_COUNT" not in co._env(None)


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://github.example.com/o/r.git", "http.https://github.example.com/.extraheader"),
        ("file:///srv/o/r.git", None),
        ("http://127.0.0.1:1/o/r.git", None),
    ],
)
def test_token_header_follows_the_https_origin_only(url: str, key: str | None) -> None:
    assert co._env(TOKEN, url).get("GIT_CONFIG_KEY_0") == key

"""Repository checkouts for the review runner (plan §6.1 "cloned outside, mounted read-only").

`GitCheckout` keeps one bare mirror per repository under a cache directory,
fetches the PR's base and head commits into it, and makes a fresh read-only
checkout of the head for each run.

The installation token reaches git only through `GIT_CONFIG_*` environment
variables (an `http.extraheader`), so it is never written to a config file,
never part of a remote URL, never on the command line, and is scrubbed from
any error text.
"""

from __future__ import annotations

import base64
import fcntl
import os
import shutil
import stat
import subprocess
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from areview.impact.git import Repo
from areview.store import Job


class CheckoutError(RuntimeError):
    pass


class CheckoutProvider(Protocol):
    def prepare(
        self, repo: str, pr: int, base_sha: str, head_sha: str, installation_id: int | None
    ) -> Path:
        """Return a local git checkout at `head_sha` that also contains `base_sha`."""
        ...

    def release(self, path: Path) -> None: ...


@contextmanager
def job_checkout(provider: CheckoutProvider, job: Job) -> Iterator[Repo]:
    # Default-branch syncs may use an all-zero before SHA (first push). Only
    # the head is required to build the wiki on such a push.
    base = job.base_sha if job.base_sha.strip("0") else job.head_sha
    path = provider.prepare(job.repo, job.pr, base, job.head_sha, job.installation_id)
    try:
        yield Repo(path)
    finally:
        provider.release(path)


class LocalCheckout:
    """An existing local repository (tests, `post-local`). Nothing to fetch or clean up."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def prepare(
        self, repo: str, pr: int, base_sha: str, head_sha: str, installation_id: int | None
    ) -> Path:
        return self.path

    def release(self, path: Path) -> None:
        return None


class GitCheckout:
    def __init__(
        self,
        cache_dir: Path,
        token_for: Callable[[int], str] | None = None,
        remote_url: str = "https://github.com/{repo}.git",
    ) -> None:
        self.cache_dir = cache_dir
        self.token_for = token_for
        self.remote_url = remote_url

    def prepare(
        self, repo: str, pr: int, base_sha: str, head_sha: str, installation_id: int | None
    ) -> Path:
        token = (
            self.token_for(installation_id)
            if self.token_for is not None and installation_id is not None
            else None
        )
        mirror = self.cache_dir / "mirrors" / (repo.replace("/", "__") + ".git")
        with _locked(mirror.with_suffix(".lock")):
            if not (mirror / "HEAD").exists():
                mirror.mkdir(parents=True, exist_ok=True)
                self._git(["init", "--quiet", "--bare", str(mirror)], token=None)
            url = self.remote_url.format(repo=repo)
            commits = dict.fromkeys((base_sha, head_sha))
            missing = [sha for sha in commits if not self._has(mirror, sha)]
            if missing:
                refspecs = [f"+refs/pull/{pr}/head:refs/pull/{pr}/head"] if pr else []
                self._git(
                    ["-C", str(mirror), "fetch", "--quiet", "--no-tags", url, *refspecs, *missing],
                    token=token,
                    url=url,
                )
            for sha in commits:
                if not self._has(mirror, sha):
                    raise CheckoutError(f"{repo}: commit {sha} not found after fetch")
        work = (
            self.cache_dir
            / "work"
            / f"{repo.replace('/', '__')}-{pr}-{head_sha[:12]}-{uuid.uuid4().hex[:8]}"
        )
        work.parent.mkdir(parents=True, exist_ok=True)
        # The sandbox mounts only this clone. Copy its objects so no alternates point
        # into the host cache and checkout permissions never affect shared hard links.
        try:
            self._git(
                ["clone", "--quiet", "--no-hardlinks", "--no-checkout", str(mirror), str(work)],
                token=None,
            )
            self._git(["-C", str(work), "checkout", "--quiet", "--detach", head_sha], token=None)
            self._git(["-C", str(work), "remote", "remove", "origin"], token=None)
            _make_read_only(work)
        except (OSError, CheckoutError):
            self.release(work)
            raise
        return work

    def release(self, path: Path) -> None:
        work_root = (self.cache_dir / "work").resolve()
        if not path.resolve().is_relative_to(work_root):
            raise CheckoutError(f"refusing to remove {path}: not a checkout made here")
        _make_writable(path)
        shutil.rmtree(path, ignore_errors=True)

    def _has(self, mirror: Path, sha: str) -> bool:
        proc = subprocess.run(
            ["git", "-C", str(mirror), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
            env=_env(None),
        )
        return proc.returncode == 0

    def _git(self, args: list[str], token: str | None, url: str = "") -> str:
        proc = subprocess.run(
            ["git", *args], capture_output=True, text=True, env=_env(token, url), check=False
        )
        if proc.returncode != 0:
            err = proc.stderr.strip()
            if token:
                err = err.replace(token, "***").replace(_basic(token), "***")
            raise CheckoutError(f"git {args[0] if args[0] != '-C' else args[2]} failed: {err}")
        return proc.stdout


def _basic(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def _env(token: str | None, url: str = "") -> dict[str, str]:
    """The git environment. The token is attached only to the HTTPS origin of `url`."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") and k not in {"SSH_AUTH_SOCK"}
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull  # ignore the operator's global config and helpers
    origin = urlsplit(url)
    if token and origin.scheme == "https" and origin.netloc and "@" not in origin.netloc:
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = f"http.https://{origin.netloc}/.extraheader"
        env["GIT_CONFIG_VALUE_0"] = f"AUTHORIZATION: basic {_basic(token)}"
    return env


@contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


_WRITE = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


def _make_read_only(root: Path) -> None:
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                p.chmod(p.stat().st_mode & ~_WRITE)
    # Directories last (bottom-up) so the walk above could still list them.
    for dirpath, _, _ in sorted(os.walk(root), key=lambda t: -len(t[0])):
        d = Path(dirpath)
        d.chmod(d.stat().st_mode & ~_WRITE)


def _make_writable(root: Path) -> None:
    if not root.exists():
        return
    root.chmod(root.stat().st_mode | stat.S_IWUSR)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if not p.is_symlink():
                p.chmod(p.stat().st_mode | stat.S_IWUSR)

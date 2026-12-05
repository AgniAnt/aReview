"""Read-only git access. Everything is read at a commit, never from the working tree."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path


class GitError(RuntimeError):
    pass


def _text(body: bytes) -> str:
    """Decode a blob the way `show` does (UTF-8 with replacement, universal newlines)."""
    return body.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class Repo:
    path: Path
    _blob_cache: dict[tuple[str, str], str | None] = field(default_factory=dict, repr=False)

    def git(self, *args: str, check: bool = True) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if check and proc.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
        return proc.stdout

    def resolve(self, ref: str) -> str:
        return self.git("rev-parse", "--verify", f"{ref}^{{commit}}").strip()

    def is_ancestor(self, before: str, after: str) -> bool:
        return (
            subprocess.run(
                ["git", "-C", str(self.path), "merge-base", "--is-ancestor", before, after],
                capture_output=True,
            ).returncode
            == 0
        )

    def show(self, sha: str, path: str) -> str | None:
        """File content at a commit, or None if it does not exist there."""
        key = (sha, path)
        if key not in self._blob_cache:
            proc = subprocess.run(
                ["git", "-C", str(self.path), "show", f"{sha}:{path}"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self._blob_cache[key] = proc.stdout if proc.returncode == 0 else None
        return self._blob_cache[key]

    def preload(self, sha: str, paths: Iterable[str]) -> None:
        """Read many files through one `git cat-file --batch`, filling `show`'s cache.

        One process per file dominates analysis time on large repositories. Anything
        this cannot answer exactly is left for `show` to read on its own."""
        wanted = [p for p in paths if (sha, p) not in self._blob_cache and "\n" not in p]
        if not wanted:
            return
        proc = subprocess.run(
            ["git", "-C", str(self.path), "cat-file", "--batch"],
            input="".join(f"{sha}:{p}\n" for p in wanted).encode(),
            capture_output=True,
        )
        if proc.returncode != 0:
            return
        data, at = proc.stdout, 0
        for path in wanted:
            end = data.find(b"\n", at)
            if end < 0:
                return
            header, at = data[at:end], end + 1
            if header.endswith(b" missing"):
                continue
            fields = header.split()
            if len(fields) != 3 or not fields[2].isdigit():
                return
            size = int(fields[2])
            body, at = data[at : at + size], at + size + 1
            if fields[1] == b"blob":
                self._blob_cache[(sha, path)] = _text(body)

    def ls_files(self, sha: str) -> list[str]:
        out = self.git("ls-tree", "-r", "--name-only", sha)
        return [line for line in out.splitlines() if line]

    def diff(self, base: str, head: str, context: int = 0) -> str:
        return self.git(
            "diff", f"--unified={context}", "--no-color", "--no-ext-diff", "-M", base, head
        )

    def grep(self, sha: str, pattern: str, pathspec: str | None = None) -> list[str]:
        args = ["grep", "-n", "-I", "-E", "-e", pattern, sha]
        if pathspec:
            args += ["--", pathspec]
        out = self.git(*args, check=False)
        prefix = f"{sha}:"
        return [line.removeprefix(prefix) for line in out.splitlines()]

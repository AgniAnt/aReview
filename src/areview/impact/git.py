"""Read-only git access. Everything is read at a commit, never from the working tree."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class GitError(RuntimeError):
    pass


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

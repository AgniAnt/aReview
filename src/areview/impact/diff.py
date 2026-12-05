"""Parse a unified diff into per-file changed line sets."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from unidiff import PatchSet  # type: ignore[attr-defined]
from unidiff.errors import UnidiffParseError

_FILE_HEADER = re.compile(r"^diff --git a/(?P<old>.+?) b/(?P<new>.+)$")


@dataclass
class FileChange:
    path: str  # head path ("" if the file was deleted)
    old_path: str  # base path ("" if the file was added)
    base_lines: set[int] = field(default_factory=set)  # removed or touched lines at base
    head_lines: set[int] = field(default_factory=set)  # added or touched lines at head
    removed_lines: set[int] = field(
        default_factory=set
    )  # lines actually deleted at base (no anchors)

    @property
    def is_added(self) -> bool:
        return not self.old_path

    @property
    def is_removed(self) -> bool:
        return not self.path

    @property
    def display_path(self) -> str:
        return self.path or self.old_path


def parse_diff(text: str) -> list[FileChange]:
    """Parse `git diff --unified=0` output.

    A pure deletion hunk has no head lines, so we mark the head line where the
    deletion happened; that way the enclosing function still counts as
    modified. Pure additions mark the base anchor line the same way.
    """
    changes: list[FileChange] = []
    for chunk in _split_files(text):
        try:
            patch = PatchSet(chunk)
        except UnidiffParseError:
            # Undetected binary or malformed content: keep the path, drop the lines.
            m = _FILE_HEADER.match(chunk.split("\n", 1)[0])
            if m:
                changes.append(FileChange(path=m.group("new"), old_path=m.group("old")))
            continue
        changes.extend(_from_patch(patch))
    return changes


def _split_files(text: str) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    for line in text.splitlines(keepends=True):
        if line.startswith("diff --git ") and current:
            chunks.append("".join(current))
            current = []
        current.append(line)
    if current:
        chunks.append("".join(current))
    return chunks


def _from_patch(patch: PatchSet) -> list[FileChange]:
    changes: list[FileChange] = []
    for pf in patch:
        # Trust the /dev/null markers, not unidiff's hunk heuristics: a deletion
        # at the top of a file looks like "+0,0" and is not a removed file.
        old = "" if pf.source_file == "/dev/null" else _strip(pf.source_file)
        new = "" if pf.target_file == "/dev/null" else _strip(pf.target_file)
        fc = FileChange(path=new, old_path=old)
        for hunk in pf:
            added = [ln.target_line_no for ln in hunk if ln.is_added and ln.target_line_no]
            removed = [ln.source_line_no for ln in hunk if ln.is_removed and ln.source_line_no]
            fc.head_lines.update(added)
            fc.base_lines.update(removed)
            fc.removed_lines.update(removed)
            # With --unified=0, target_start is the head line just before the deletion.
            if removed and not added and new and hunk.target_start > 0:
                fc.head_lines.add(hunk.target_start)
            if added and not removed and old and hunk.source_start > 0:
                fc.base_lines.add(hunk.source_start)
        changes.append(fc)
    return changes


def _strip(name: str) -> str:
    for prefix in ("a/", "b/"):
        if name.startswith(prefix):
            return name[len(prefix) :]
    return name

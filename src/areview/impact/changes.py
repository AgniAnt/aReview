"""Step 1: analyze changes (spec §3.1)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from areview.impact.diff import FileChange
from areview.impact.git import Repo
from areview.impact.pyast import Definition, SymbolKind, collect_definitions, innermost, parse


class ChangeKind(StrEnum):
    ADDED = "added"
    REMOVED = "removed"
    MODIFIED = "modified"


@dataclass(frozen=True)
class ChangedSymbol:
    file: str
    qualname: str
    module: str
    kind: SymbolKind
    change: ChangeKind
    base_lines: tuple[int, int] | None
    head_lines: tuple[int, int] | None
    changed_lines: tuple[int, ...]  # head lines (base lines for a removed symbol)
    base_def: Definition | None = field(default=None, compare=False, repr=False)
    head_def: Definition | None = field(default=None, compare=False, repr=False)

    @property
    def full_name(self) -> str:
        return f"{self.module}.{self.qualname}" if self.module else self.qualname

    def to_dict(self) -> dict[str, object]:
        return {
            "file": self.file,
            "qualname": self.qualname,
            "kind": self.kind.value,
            "change": self.change.value,
            "base_lines": list(self.base_lines) if self.base_lines else None,
            "head_lines": list(self.head_lines) if self.head_lines else None,
            "changed_lines": list(self.changed_lines),
        }


@dataclass(frozen=True)
class ParseError:
    file: str
    ref: str  # "base" | "head"
    message: str


@dataclass
class ChangeAnalysis:
    changed_symbols: list[ChangedSymbol]
    parse_errors: list[ParseError]
    files: list[FileChange]


def analyze_changes(repo: Repo, base: str, head: str, files: list[FileChange]) -> ChangeAnalysis:
    symbols: list[ChangedSymbol] = []
    errors: list[ParseError] = []
    for fc in files:
        if not fc.display_path.endswith(".py"):
            continue
        base_defs = _defs(repo, base, fc.old_path, "base", errors) if fc.old_path else []
        head_defs = _defs(repo, head, fc.path, "head", errors) if fc.path else []
        if base_defs is None or head_defs is None:
            continue
        symbols.extend(_classify(fc, base_defs, head_defs))
    return ChangeAnalysis(symbols, errors, files)


def _defs(
    repo: Repo, sha: str, path: str, ref: str, errors: list[ParseError]
) -> list[Definition] | None:
    source = repo.show(sha, path)
    if source is None:
        return []
    try:
        return collect_definitions(parse(source, path), path)
    except SyntaxError as e:
        errors.append(ParseError(path, ref, f"{e.msg} (line {e.lineno})"))
        return None


def _classify(
    fc: FileChange, base_defs: list[Definition], head_defs: list[Definition]
) -> list[ChangedSymbol]:
    base_by = {d.qualname: d for d in base_defs}
    head_by = {d.qualname: d for d in head_defs}

    touched_head: dict[str, set[int]] = {}
    for line in fc.head_lines:
        d = innermost(head_defs, line)
        if d:
            touched_head.setdefault(d.qualname, set()).add(line)
    touched_base: dict[str, set[int]] = {}
    for line in fc.base_lines:
        d = innermost(base_defs, line)
        if d:
            touched_base.setdefault(d.qualname, set()).add(line)

    out: list[ChangedSymbol] = []
    for name, hd in head_by.items():
        bd = base_by.get(name)
        if bd is None:
            out.append(_sym(fc.path, hd, None, hd, ChangeKind.ADDED, range(hd.start, hd.end + 1)))
        elif name in touched_head or name in touched_base:
            lines = touched_head.get(name) or {hd.def_line}
            out.append(_sym(fc.path, hd, bd, hd, ChangeKind.MODIFIED, lines))
    for name, bd in base_by.items():
        if name not in head_by:
            out.append(
                _sym(fc.old_path, bd, bd, None, ChangeKind.REMOVED, range(bd.start, bd.end + 1))
            )
    out.sort(key=lambda s: (s.file, s.changed_lines[:1], s.qualname))
    return out


def _sym(
    file: str,
    d: Definition,
    bd: Definition | None,
    hd: Definition | None,
    change: ChangeKind,
    lines: Iterable[int],
) -> ChangedSymbol:
    return ChangedSymbol(
        file=file,
        qualname=d.qualname,
        module=d.module,
        kind=d.kind,
        change=change,
        base_lines=(bd.start, bd.end) if bd else None,
        head_lines=(hd.start, hd.end) if hd else None,
        changed_lines=tuple(sorted(lines)),
        base_def=bd,
        head_def=hd,
    )

"""Step 2: build the call graph (spec §3.2).

Resolution is deliberately conservative: a call is resolved only through
module-level names, imports (including aliases and relative imports),
`self.`/`cls.` inside the defining class, and `Class(...)` constructors.
Anything else is counted in `unresolved_calls` and never guessed.
"""

from __future__ import annotations

import ast
import builtins
from collections import defaultdict
from dataclasses import dataclass, field
from enum import StrEnum

from areview.impact.git import Repo
from areview.impact.pyast import (
    Definition,
    SymbolKind,
    collect_definitions,
    innermost,
    module_name,
    parse,
)

_BUILTINS = frozenset(dir(builtins))


@dataclass(frozen=True)
class CallArgs:
    positional: int
    keywords: tuple[str, ...]
    star_args: bool  # call uses *x
    star_kwargs: bool  # call uses **y

    def to_dict(self) -> dict[str, object]:
        return {
            "positional": self.positional,
            "keywords": list(self.keywords),
            "star_args": self.star_args,
            "star_kwargs": self.star_kwargs,
        }


@dataclass(frozen=True)
class CallSite:
    callee: str  # full dotted target name (may not exist at head)
    caller: str  # full name of the enclosing def, or "<module>"
    file: str
    line: int
    args: CallArgs
    implicit_first: bool  # first parameter (self/cls) is bound implicitly
    resolved: bool  # callee exists as a definition at head
    in_diff: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "callee": self.callee,
            "caller": self.caller,
            "file": self.file,
            "line": self.line,
            "in_diff": self.in_diff,
            "args": self.args.to_dict(),
        }


@dataclass
class CallGraph:
    definitions: dict[str, Definition]  # full name -> definition
    call_sites: list[CallSite]
    unresolved_calls: int
    parse_errors: dict[str, str] = field(default_factory=dict)
    # class full name -> its bases as project class names; None for one we cannot follow
    bases: dict[str, tuple[str | None, ...]] = field(default_factory=dict)
    _by_callee: dict[str, list[CallSite]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        idx: dict[str, list[CallSite]] = defaultdict(list)
        for cs in self.call_sites:
            idx[cs.callee].append(cs)
        self._by_callee = dict(idx)

    def callers_of(self, full_name: str) -> list[CallSite]:
        return list(self._by_callee.get(full_name, []))

    def in_degree(self, full_name: str) -> int:
        return len({cs.caller for cs in self._by_callee.get(full_name, [])})

    def transitive_callers(self, full_name: str, depth: int) -> list[CallSite]:
        """Call sites up to `depth` hops away. Depth 1 is the direct callers."""
        seen: set[tuple[str, int]] = set()
        out: list[CallSite] = []
        frontier = [full_name]
        for _ in range(max(depth, 0)):
            nxt: list[str] = []
            for name in frontier:
                for cs in self._by_callee.get(name, []):
                    key = (cs.file, cs.line)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(cs)
                    if cs.caller != "<module>":
                        nxt.append(cs.caller)
            frontier = nxt
        return out


class Lookup(StrEnum):
    FOUND = "found"  # another definition answers the name
    ABSENT = "absent"  # every place it could come from was checked
    UNKNOWN = "unknown"  # something we cannot follow may provide it


def lookup_missing_method(graph: CallGraph, name: str) -> tuple[Lookup, Definition | None]:
    """Where `module.Class.method` comes from when the class no longer defines it.

    A name that is not a method of a class still defined at head is simply ABSENT.
    Inheritance is searched depth-first, which is enough to tell found from absent."""
    owner, _, method = name.rpartition(".")
    cls = graph.definitions.get(owner)
    if cls is None or cls.kind is not SymbolKind.CLASS:
        return Lookup.ABSENT, None
    if _provides_dynamically(cls, method):
        return Lookup.UNKNOWN, None
    uncertain = False
    seen = {owner}
    pending = list(graph.bases.get(owner, ()))
    while pending:
        base = pending.pop(0)
        if base is None:
            uncertain = True
            continue
        if base in seen:
            continue
        seen.add(base)
        found = graph.definitions.get(f"{base}.{method}")
        if found is not None:
            return Lookup.FOUND, found
        definition = graph.definitions[base]
        uncertain = uncertain or _provides_dynamically(definition, method)
        pending = [*graph.bases.get(base, ()), *pending]
    if _subclass_defines(graph, owner, method):
        uncertain = True  # a template method: `self.x()` may dispatch downwards
    return (Lookup.UNKNOWN if uncertain else Lookup.ABSENT), None


def _provides_dynamically(cls: Definition, method: str) -> bool:
    """An attribute assignment or `__getattr__` that could stand in for a method."""
    for node in ast.walk(cls.node):
        if isinstance(node, ast.FunctionDef) and node.name == "__getattr__":
            return True
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == method:
                    return True
                if isinstance(target, ast.Attribute) and target.attr == method:
                    return True
    return False


def _subclass_defines(graph: CallGraph, owner: str, method: str) -> bool:
    found = {owner}
    grew = True
    while grew:
        grew = False
        for name, bases in graph.bases.items():
            if name not in found and found.intersection(b for b in bases if b):
                if f"{name}.{method}" in graph.definitions:
                    return True
                found.add(name)
                grew = True
    return False


def build_call_graph(repo: Repo, sha: str, files: list[str] | None = None) -> CallGraph:
    paths = [p for p in (files if files is not None else repo.ls_files(sha)) if p.endswith(".py")]
    trees: dict[str, ast.Module] = {}
    errors: dict[str, str] = {}
    repo.preload(sha, paths)
    for p in paths:
        src = repo.show(sha, p)
        if src is None:
            continue
        try:
            trees[p] = parse(src, p)
        except SyntaxError as e:
            errors[p] = f"{e.msg} (line {e.lineno})"

    defs_by_file = {p: collect_definitions(t, p) for p, t in trees.items()}
    definitions = {d.full_name: d for ds in defs_by_file.values() for d in ds}
    modules = {d.module for ds in defs_by_file.values() for d in ds} | {
        _module_of(p) for p in trees
    }

    sites: list[CallSite] = []
    bases: dict[str, tuple[str | None, ...]] = {}
    unresolved = 0
    for p, tree in trees.items():
        resolver = _Resolver(p, tree, definitions, modules, defs_by_file[p])
        for d in defs_by_file[p]:
            if isinstance(d.node, ast.ClassDef):
                bases[d.full_name] = resolver.bases(d.node)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            site = resolver.resolve(node)
            if site is None:
                if not _is_builtin_call(node):
                    unresolved += 1
                continue
            sites.append(site)
    return CallGraph(definitions, sites, unresolved, errors, bases)


def _module_of(path: str) -> str:
    return module_name(path)


def _is_builtin_call(node: ast.Call) -> bool:
    return isinstance(node.func, ast.Name) and node.func.id in _BUILTINS


def _dotted(node: ast.expr) -> list[str] | None:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return list(reversed(parts))
    return None


class _Resolver:
    def __init__(
        self,
        path: str,
        tree: ast.Module,
        definitions: dict[str, Definition],
        modules: set[str],
        local_defs: list[Definition],
    ) -> None:
        self.path = path
        self.module = _module_of(path)
        self.definitions = definitions
        self.modules = modules
        self.local_defs = local_defs
        self.imports = self._collect_imports(tree)
        self.top_level = {d.qualname for d in local_defs if "." not in d.qualname}

    def _collect_imports(self, tree: ast.Module) -> dict[str, str]:
        is_pkg = self.path.endswith("__init__.py")
        pkg_parts = self.module.split(".") if self.module else []
        if not is_pkg and pkg_parts:
            pkg_parts = pkg_parts[:-1]
        out: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        out[a.asname] = a.name
                    else:
                        out[a.name.split(".")[0]] = a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base_parts = (
                        pkg_parts[: len(pkg_parts) - (node.level - 1)]
                        if node.level > 1
                        else pkg_parts
                    )
                    base = ".".join([*base_parts, *([node.module] if node.module else [])])
                else:
                    base = node.module or ""
                for a in node.names:
                    if a.name == "*":
                        continue
                    target = f"{base}.{a.name}" if base else a.name
                    out[a.asname or a.name] = target
        return out

    def bases(self, node: ast.ClassDef) -> tuple[str | None, ...]:
        out: list[str | None] = []
        for expr in node.bases:
            parts = _dotted(expr.value if isinstance(expr, ast.Subscript) else expr)
            if parts == ["object"]:
                continue
            target = None
            if parts and parts[0] in self.imports:
                target = ".".join([self.imports[parts[0]], *parts[1:]])
            elif parts and parts[0] in self.top_level:
                local = ".".join(parts)
                target = f"{self.module}.{local}" if self.module else local
            found = self.definitions.get(target) if target else None
            out.append(target if found and found.kind is SymbolKind.CLASS else None)
        return tuple(out)

    def _enclosing(self, line: int) -> Definition | None:
        funcs = [d for d in self.local_defs if d.kind is not SymbolKind.CLASS]
        return innermost(funcs, line)

    def resolve(self, node: ast.Call) -> CallSite | None:
        parts = _dotted(node.func)
        if not parts:
            return None
        enclosing = self._enclosing(node.lineno)
        target: str | None = None
        implicit_first = False

        head = parts[0]
        if head in ("self", "cls") and len(parts) == 2 and enclosing and enclosing.class_name:
            target = f"{self.module}.{enclosing.class_name}.{parts[1]}"
            implicit_first = True
        elif len(parts) == 1 and head in self.top_level:
            target = f"{self.module}.{head}" if self.module else head
        elif head in self.imports:
            target = ".".join([self.imports[head], *parts[1:]])
        elif head in self.top_level:
            target = ".".join([f"{self.module}.{head}" if self.module else head, *parts[1:]])
        if target is None:
            return None

        resolved_def = self.definitions.get(target)
        if resolved_def is not None and resolved_def.kind is SymbolKind.CLASS:
            init = f"{target}.__init__"
            if init not in self.definitions:
                return None  # default constructor: nothing to check
            target = init
            resolved_def = self.definitions[init]
            implicit_first = True
        elif (
            resolved_def is not None
            and resolved_def.kind is SymbolKind.METHOD
            and not implicit_first
        ):
            # Class.method(...) called unbound: classmethods still bind cls.
            implicit_first = "classmethod" in resolved_def.decorators
        elif (
            resolved_def is not None
            and implicit_first
            and "staticmethod" in resolved_def.decorators
        ):
            implicit_first = False

        resolved = resolved_def is not None
        if not resolved and not self._points_into_project(target):
            return None

        args = CallArgs(
            positional=sum(1 for a in node.args if not isinstance(a, ast.Starred)),
            keywords=tuple(k.arg for k in node.keywords if k.arg is not None),
            star_args=any(isinstance(a, ast.Starred) for a in node.args),
            star_kwargs=any(k.arg is None for k in node.keywords),
        )
        caller = enclosing.full_name if enclosing else "<module>"
        return CallSite(
            callee=target,
            caller=caller,
            file=self.path,
            line=node.lineno,
            args=args,
            implicit_first=implicit_first,
            resolved=resolved,
        )

    def _points_into_project(self, target: str) -> bool:
        """A dangling target is kept only if its module is part of this project."""
        mod = target.rsplit(".", 1)[0]
        while mod:
            if mod in self.modules:
                return True
            if "." not in mod:
                break
            mod = mod.rsplit(".", 1)[0]
        return False

"""Python `ast` helpers shared by the change-impact steps (spec §3)."""

from __future__ import annotations

import ast
import warnings
from dataclasses import dataclass
from enum import StrEnum

FuncNode = ast.FunctionDef | ast.AsyncFunctionDef
DefNode = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


class SymbolKind(StrEnum):
    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"


@dataclass(frozen=True)
class Definition:
    file: str
    module: str
    qualname: str  # module-local, e.g. "calculate_discount" or "Cart.total"
    kind: SymbolKind
    start: int  # first line, including decorators
    end: int
    node: DefNode
    class_name: str | None  # enclosing class for methods

    @property
    def full_name(self) -> str:
        return f"{self.module}.{self.qualname}" if self.module else self.qualname

    @property
    def def_line(self) -> int:
        return self.node.lineno

    @property
    def decorators(self) -> list[str]:
        return [_decorator_name(d) for d in self.node.decorator_list]


def module_name(path: str) -> str:
    """`pkg/mod.py` -> `pkg.mod`; `pkg/__init__.py` -> `pkg`; a leading `src/` is dropped."""
    parts = path.removesuffix(".py").split("/")
    if parts and parts[0] == "src" and len(parts) > 1:
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def parse(source: str, path: str) -> ast.Module:
    # Old code often has invalid escape sequences; those warnings are noise here.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source, filename=path, type_comments=False)


def collect_definitions(tree: ast.Module, file: str) -> list[Definition]:
    module = module_name(file)
    out: list[Definition] = []

    def visit(body: list[ast.stmt], prefix: str, cls: str | None, in_func: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
                qual = f"{prefix}{node.name}"
                if isinstance(node, ast.ClassDef):
                    kind = SymbolKind.CLASS
                elif cls is not None and not in_func:
                    kind = SymbolKind.METHOD
                else:
                    kind = SymbolKind.FUNCTION
                start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end = node.end_lineno or node.lineno
                out.append(
                    Definition(
                        file=file,
                        module=module,
                        qualname=qual,
                        kind=kind,
                        start=start,
                        end=end,
                        node=node,
                        class_name=cls if kind is SymbolKind.METHOD else None,
                    )
                )
                if isinstance(node, ast.ClassDef):
                    visit(node.body, f"{qual}.", qual, False)
                else:
                    visit(node.body, f"{qual}.<locals>.", cls, True)
            elif isinstance(node, ast.If | ast.Try | ast.With | ast.For | ast.While):
                # Definitions nested in control flow at module/class level still count.
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.stmt):
                        visit([child], prefix, cls, in_func)
                for handler in getattr(node, "handlers", []):
                    visit(handler.body, prefix, cls, in_func)

    visit(tree.body, "", None, False)
    return out


def innermost(defs: list[Definition], line: int) -> Definition | None:
    best: Definition | None = None
    for d in defs:
        if d.start <= line <= d.end and (
            best is None or (d.end - d.start) < (best.end - best.start)
        ):
            best = d
    return best


def _decorator_name(node: ast.expr) -> str:
    if isinstance(node, ast.Call):
        node = node.func
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))

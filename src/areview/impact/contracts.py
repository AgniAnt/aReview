"""Step 3: detect contract changes (spec §3.3)."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import StrEnum

from areview.impact.pyast import FuncNode


class ParamKind(StrEnum):
    POSITIONAL_ONLY = "positional_only"
    POSITIONAL_OR_KEYWORD = "positional_or_keyword"
    KEYWORD_ONLY = "keyword_only"


@dataclass(frozen=True)
class Param:
    name: str
    kind: ParamKind
    has_default: bool


@dataclass(frozen=True)
class Signature:
    params: tuple[Param, ...]
    vararg: str | None
    kwarg: str | None

    @property
    def positional(self) -> list[Param]:
        return [p for p in self.params if p.kind is not ParamKind.KEYWORD_ONLY]

    def render(self, name: str) -> str:
        out: list[str] = []
        pos_only_done = False
        for p in self.params:
            if p.kind is ParamKind.KEYWORD_ONLY and self.vararg is None and "*" not in out:
                out.append("*")
            if (
                not pos_only_done
                and p.kind is not ParamKind.POSITIONAL_ONLY
                and any(q.kind is ParamKind.POSITIONAL_ONLY for q in self.params)
            ):
                out.append("/")
                pos_only_done = True
            if p.kind is ParamKind.KEYWORD_ONLY and self.vararg and f"*{self.vararg}" not in out:
                out.append(f"*{self.vararg}")
            out.append(f"{p.name}=..." if p.has_default else p.name)
        if self.vararg and f"*{self.vararg}" not in out:
            out.append(f"*{self.vararg}")
        if self.kwarg:
            out.append(f"**{self.kwarg}")
        return f"{name}({', '.join(out)})"


def signature_of(node: FuncNode) -> Signature:
    a: ast.arguments = node.args
    positional = [*a.posonlyargs, *a.args]
    n_defaults = len(a.defaults)
    first_default = len(positional) - n_defaults
    params: list[Param] = []
    for i, arg in enumerate(positional):
        kind = (
            ParamKind.POSITIONAL_ONLY if i < len(a.posonlyargs) else ParamKind.POSITIONAL_OR_KEYWORD
        )
        params.append(Param(arg.arg, kind, i >= first_default))
    for arg, default in zip(a.kwonlyargs, a.kw_defaults, strict=True):
        params.append(Param(arg.arg, ParamKind.KEYWORD_ONLY, default is not None))
    return Signature(
        params=tuple(params),
        vararg=a.vararg.arg if a.vararg else None,
        kwarg=a.kwarg.arg if a.kwarg else None,
    )


@dataclass(frozen=True)
class ContractChange:
    reasons: tuple[str, ...]
    base: Signature
    head: Signature


def compare(base: Signature, head: Signature) -> ContractChange | None:
    """A contract change exists if a parameter is added without a default,
    removed, renamed, reordered, loses its default, or changes kind in a way
    that can break existing callers."""
    reasons: list[str] = []
    base_by = {p.name: p for p in base.params}
    head_by = {p.name: p for p in head.params}

    base_pos = [p.name for p in base.positional]
    head_pos = [p.name for p in head.positional]
    for i, (b, h) in enumerate(zip(base_pos, head_pos, strict=False)):
        if b != h:
            if b in head_by and h in base_by:
                reasons.append(
                    f"positional parameters reordered at position {i + 1} ('{b}' -> '{h}')"
                )
            elif b not in head_by and h not in base_by:
                reasons.append(f"parameter '{b}' renamed to '{h}'")
            break

    for name, bp in base_by.items():
        hp = head_by.get(name)
        if hp is None:
            if not (head.kwarg and bp.kind is not ParamKind.POSITIONAL_ONLY):
                reasons.append(f"parameter '{name}' removed")
            continue
        if bp.has_default and not hp.has_default:
            reasons.append(f"parameter '{name}' lost its default")
        if bp.kind is not hp.kind and (
            hp.kind is ParamKind.KEYWORD_ONLY
            or (hp.kind is ParamKind.POSITIONAL_ONLY and bp.kind is ParamKind.POSITIONAL_OR_KEYWORD)
        ):
            reasons.append(f"parameter '{name}' changed from {bp.kind.value} to {hp.kind.value}")

    for name, hp in head_by.items():
        if name not in base_by and not hp.has_default:
            reasons.append(f"parameter '{name}' added without a default")

    if base.vararg and not head.vararg:
        reasons.append(f"*{base.vararg} removed")
    if base.kwarg and not head.kwarg:
        reasons.append(f"**{base.kwarg} removed")

    if not reasons:
        return None
    # Deduplicate while keeping order (a rename also shows as removed + added).
    seen: list[str] = []
    for r in reasons:
        if r not in seen:
            seen.append(r)
    return ContractChange(tuple(seen), base, head)

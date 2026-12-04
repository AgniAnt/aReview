"""Binding checker: does a call site still bind to a signature? (spec §3.3, D3)

It answers `binds`, `fails`, or `unknown`, and it MUST NOT answer `fails` when
the honest answer is `unknown` (plan §3 exit criteria). Calls that use `*x` or
`**y`, and callees wrapped by decorators that may change the signature, are
`unknown`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from areview.impact.callgraph import CallArgs
from areview.impact.contracts import ParamKind, Signature

# Decorators known to preserve the call signature for our purposes.
SIGNATURE_PRESERVING = frozenset(
    {
        "staticmethod",
        "classmethod",
        "abstractmethod",
        "abc.abstractmethod",
        "override",
        "typing.override",
        "typing_extensions.override",
        "functools.wraps",
        "wraps",
        "functools.cache",
        "cache",
        "functools.lru_cache",
        "lru_cache",
        "overload",
        "typing.overload",
        "deprecated",
    }
)


class BindStatus(StrEnum):
    BINDS = "binds"
    FAILS = "fails"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class BindResult:
    status: BindStatus
    reason: str = ""


def check_binding(
    sig: Signature,
    call: CallArgs,
    implicit_first: bool = False,
    decorators: list[str] | None = None,
) -> BindResult:
    unknown_decorators = [d for d in (decorators or []) if d not in SIGNATURE_PRESERVING]
    if unknown_decorators:
        return BindResult(BindStatus.UNKNOWN, f"decorated with {', '.join(unknown_decorators)}")
    if call.star_args or call.star_kwargs:
        return BindResult(BindStatus.UNKNOWN, "call unpacks *args or **kwargs")

    params = list(sig.params)
    if implicit_first:
        if not params or params[0].kind is ParamKind.KEYWORD_ONLY:
            return BindResult(BindStatus.UNKNOWN, "no parameter to bind self/cls to")
        params = params[1:]

    positional = [p for p in params if p.kind is not ParamKind.KEYWORD_ONLY]
    if call.positional > len(positional) and sig.vararg is None:
        return BindResult(
            BindStatus.FAILS,
            f"passes {call.positional} positional argument(s) but at most {len(positional)} accepted",
        )

    bound = {p.name for p in positional[: call.positional]}
    by_name = {p.name: p for p in params}
    for kw in call.keywords:
        if kw in bound:
            return BindResult(BindStatus.FAILS, f"multiple values for argument '{kw}'")
        p = by_name.get(kw)
        if p is None or p.kind is ParamKind.POSITIONAL_ONLY:
            if sig.kwarg is not None:
                continue
            if p is not None:
                return BindResult(
                    BindStatus.FAILS, f"positional-only argument '{kw}' passed by keyword"
                )
            return BindResult(BindStatus.FAILS, f"unexpected keyword argument '{kw}'")
        bound.add(kw)

    missing = [p.name for p in params if not p.has_default and p.name not in bound]
    if missing:
        names = ", ".join(f"'{m}'" for m in missing)
        return BindResult(BindStatus.FAILS, f"missing required argument(s) {names}")
    return BindResult(BindStatus.BINDS)

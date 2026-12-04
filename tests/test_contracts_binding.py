from __future__ import annotations

import ast

import pytest

from areview.impact.binding import BindStatus, check_binding
from areview.impact.callgraph import CallArgs
from areview.impact.contracts import Signature, compare, signature_of


def sig(src: str) -> Signature:
    node = ast.parse(src).body[0]
    assert isinstance(node, ast.FunctionDef)
    return signature_of(node)


def call(
    pos: int = 0, kw: tuple[str, ...] = (), star: bool = False, dstar: bool = False
) -> CallArgs:
    return CallArgs(pos, kw, star, dstar)


@pytest.mark.parametrize(
    ("base", "head", "fragment"),
    [
        ("def f(a, b): ...", "def f(a, b, c): ...", "'c' added without a default"),
        ("def f(a, b): ...", "def f(a): ...", "'b' removed"),
        ("def f(a, b): ...", "def f(a, x): ...", "renamed to 'x'"),
        ("def f(a, b): ...", "def f(b, a): ...", "reordered"),
        ("def f(a, b=1): ...", "def f(a, b): ...", "lost its default"),
        ("def f(a, b): ...", "def f(a, *, b): ...", "keyword_only"),
        ("def f(a, *args): ...", "def f(a): ...", "*args removed"),
        ("def f(a, **kw): ...", "def f(a): ...", "**kw removed"),
    ],
)
def test_contract_changes(base: str, head: str, fragment: str) -> None:
    cc = compare(sig(base), sig(head))
    assert cc is not None
    assert any(fragment in r for r in cc.reasons), cc.reasons


@pytest.mark.parametrize(
    ("base", "head"),
    [
        ("def f(a): ...", "def f(a, b=None): ..."),
        ("def f(a): ...", "def f(a, *, flag=False): ..."),
        ("def f(a, b): ...", "def f(a, b, *args, **kwargs): ..."),
        ("def f(a, b): ...", "def f(a, b=2): ..."),
    ],
)
def test_compatible_changes(base: str, head: str) -> None:
    assert compare(sig(base), sig(head)) is None


def test_binding_basics() -> None:
    s = sig("def f(a, b, c=1, *, d, e=2): ...")
    assert check_binding(s, call(2, ("d",))).status is BindStatus.BINDS
    assert check_binding(s, call(1, ("b", "d"))).status is BindStatus.BINDS
    r = check_binding(s, call(2))
    assert r.status is BindStatus.FAILS and "'d'" in r.reason
    assert check_binding(s, call(4, ("d",))).status is BindStatus.FAILS
    assert check_binding(s, call(2, ("a", "d"))).status is BindStatus.FAILS
    assert check_binding(s, call(2, ("d", "zzz"))).status is BindStatus.FAILS


def test_binding_positional_only_and_kwargs() -> None:
    s = sig("def f(a, /, b): ...")
    assert check_binding(s, call(1, ("a",))).status is BindStatus.FAILS
    s2 = sig("def f(a, **kw): ...")
    assert check_binding(s2, call(1, ("anything",))).status is BindStatus.BINDS
    s3 = sig("def f(*args): ...")
    assert check_binding(s3, call(9)).status is BindStatus.BINDS


def test_binding_implicit_self() -> None:
    s = sig("def m(self, key, default=None): ...")
    assert check_binding(s, call(1), implicit_first=True).status is BindStatus.BINDS
    assert check_binding(s, call(1, ("fallback",)), implicit_first=True).status is BindStatus.FAILS


def test_binding_never_fails_when_unknown() -> None:
    s = sig("def f(a, b, c): ...")
    assert check_binding(s, call(1, star=True)).status is BindStatus.UNKNOWN
    assert check_binding(s, call(1, dstar=True)).status is BindStatus.UNKNOWN
    assert check_binding(s, call(1), decorators=["app.route"]).status is BindStatus.UNKNOWN
    assert check_binding(s, call(1), decorators=["staticmethod"]).status is BindStatus.FAILS

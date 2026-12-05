"""Run the three change-impact steps and produce candidate bugs (spec §3)."""

from __future__ import annotations

from dataclasses import dataclass, field

from areview.impact.binding import BindResult, BindStatus, check_binding
from areview.impact.callgraph import (
    CallGraph,
    CallSite,
    Lookup,
    build_call_graph,
    lookup_missing_method,
)
from areview.impact.changes import ChangeAnalysis, ChangedSymbol, ChangeKind, analyze_changes
from areview.impact.contracts import ContractChange, compare, signature_of
from areview.impact.diff import FileChange, parse_diff
from areview.impact.git import Repo
from areview.impact.pyast import FuncNode, SymbolKind
from areview.schema.bugs import BugCategory


@dataclass(frozen=True)
class FailingCall:
    site: CallSite
    reason: str


@dataclass(frozen=True)
class ImpactCandidate:
    """A deterministic candidate bug. Each becomes at most one `bugs` entry."""

    symbol: ChangedSymbol
    category: BugCategory
    contract: ContractChange | None
    failing_calls: tuple[FailingCall, ...]

    @property
    def anchor_file(self) -> str:
        return self.symbol.file

    @property
    def anchor_line(self) -> int:
        d = self.symbol.head_def or self.symbol.base_def
        return d.def_line if d else self.symbol.changed_lines[0]

    def to_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol.full_name,
            "file": self.anchor_file,
            "line": self.anchor_line,
            "category": self.category.value,
            "contract_reasons": list(self.contract.reasons) if self.contract else [],
            "failing_calls": [
                {**fc.site.to_dict(), "reason": fc.reason} for fc in self.failing_calls
            ],
        }


@dataclass
class ImpactReport:
    base: str
    head: str
    changes: ChangeAnalysis
    graph: CallGraph
    contract_changes: dict[str, ContractChange]
    call_sites: list[CallSite]  # callers of changed symbols, up to the depth limit
    candidates: list[ImpactCandidate]
    unknown_bindings: list[tuple[CallSite, str]] = field(default_factory=list)

    @property
    def files(self) -> list[FileChange]:
        return self.changes.files

    def changed_paths(self) -> set[str]:
        return {f.path for f in self.files if f.path}

    def to_dict(self) -> dict[str, object]:
        return {
            "base": self.base,
            "head": self.head,
            "changed_symbols": [s.to_dict() for s in self.changes.changed_symbols],
            "parse_errors": [e.__dict__ for e in self.changes.parse_errors],
            "contract_changes": {
                k: {
                    "reasons": list(v.reasons),
                    "base": v.base.render(k.rsplit(".", 1)[-1]),
                    "head": v.head.render(k.rsplit(".", 1)[-1]),
                }
                for k, v in self.contract_changes.items()
            },
            "call_sites": [cs.to_dict() for cs in self.call_sites],
            "unresolved_calls": self.graph.unresolved_calls,
            "unknown_bindings": [{**cs.to_dict(), "reason": r} for cs, r in self.unknown_bindings],
            "candidates": [c.to_dict() for c in self.candidates],
        }


def run_impact(repo: Repo, base: str, head: str, depth: int = 2) -> ImpactReport:
    base_sha, head_sha = repo.resolve(base), repo.resolve(head)
    files = parse_diff(repo.diff(base_sha, head_sha))
    changes = analyze_changes(repo, base_sha, head_sha, files)
    graph = build_call_graph(repo, head_sha)

    head_changed: dict[str, set[int]] = {f.path: f.head_lines for f in files if f.path}

    def mark(cs: CallSite) -> CallSite:
        in_diff = cs.line in head_changed.get(cs.file, set())
        return CallSite(**{**cs.__dict__, "in_diff": in_diff})

    contract_changes: dict[str, ContractChange] = {}
    call_sites: list[CallSite] = []
    candidates: list[ImpactCandidate] = []
    unknown: list[tuple[CallSite, str]] = []

    for sym in changes.changed_symbols:
        if sym.kind is SymbolKind.CLASS:
            continue
        target = _call_target(sym)
        sites = [mark(cs) for cs in graph.transitive_callers(target, depth)]
        call_sites.extend(sites)
        direct = [cs for cs in sites if cs.callee == target]

        if sym.change is ChangeKind.REMOVED:
            broken = _calls_broken_by_removal(
                graph, sym, [cs for cs in direct if not cs.resolved], unknown
            )
            if broken:
                candidates.append(
                    ImpactCandidate(sym, BugCategory.MISSING_CALLER_UPDATE, None, tuple(broken))
                )
            continue

        if sym.change is not ChangeKind.MODIFIED or not sym.base_def or not sym.head_def:
            continue
        base_node, head_node = sym.base_def.node, sym.head_def.node
        if not isinstance(base_node, FuncNode) or not isinstance(head_node, FuncNode):
            continue
        cc = compare(signature_of(base_node), signature_of(head_node))
        if cc is None:
            continue
        contract_changes[sym.full_name] = cc

        failing: list[FailingCall] = []
        for cs in direct:
            res: BindResult = check_binding(
                cc.head, cs.args, cs.implicit_first, sym.head_def.decorators
            )
            if res.status is BindStatus.FAILS:
                failing.append(FailingCall(cs, res.reason))
            elif res.status is BindStatus.UNKNOWN:
                unknown.append((cs, res.reason))
        if failing:
            candidates.append(
                ImpactCandidate(sym, BugCategory.CONTRACT_MISMATCH, cc, tuple(failing))
            )

    return ImpactReport(
        base=base_sha,
        head=head_sha,
        changes=changes,
        graph=graph,
        contract_changes=contract_changes,
        call_sites=call_sites,
        candidates=candidates,
        unknown_bindings=unknown,
    )


def _calls_broken_by_removal(
    graph: CallGraph,
    sym: ChangedSymbol,
    dangling: list[CallSite],
    unknown: list[tuple[CallSite, str]],
) -> list[FailingCall]:
    """Which calls to a removed definition really fail. A removed method may still be
    inherited; what cannot be followed is recorded as unknown, never as broken."""
    if not dangling:
        return []
    status, inherited = lookup_missing_method(graph, sym.full_name)
    if status is Lookup.UNKNOWN:
        reason = f"'{sym.qualname}' was removed; it may still come from elsewhere in the class"
        unknown.extend((cs, reason) for cs in dangling)
        return []
    if inherited is not None and isinstance(inherited.node, FuncNode):
        broken = []
        for cs in dangling:
            res = check_binding(
                signature_of(inherited.node), cs.args, cs.implicit_first, inherited.decorators
            )
            if res.status is BindStatus.FAILS:
                reason = f"now reaches inherited '{inherited.qualname}': {res.reason}"
                broken.append(FailingCall(cs, reason))
            elif res.status is BindStatus.UNKNOWN:
                unknown.append((cs, res.reason))
        return broken
    return [FailingCall(cs, f"calls removed '{sym.qualname}'") for cs in dangling]


def _call_target(sym: ChangedSymbol) -> str:
    """Calls to a class resolve to `Class.__init__`, so methods and functions map 1:1."""
    return sym.full_name

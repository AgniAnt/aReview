"""The six risk factors (spec §7.2). Each scores 0-10 and explains itself.

Total score = sum(factor score x weight), weights sum to 10, so 0-100.

Every factor is non-decreasing in the size of the change: adding more files
or lines never lowers a factor. Larger PRs tend to get lazier review (spec
§7.2 rev 2), so size must never buy a lower score. Nothing here divides by
diff size.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from areview.impact.callgraph import Lookup, lookup_missing_method
from areview.impact.git import Repo
from areview.impact.pipeline import ImpactReport, run_impact
from areview.risk import RiskConfig
from areview.risk.hardblocks import glob_match

SOURCE_EXTS = frozenset(
    [
        ".py",
        ".pyi",
        ".js",
        ".jsx",
        ".ts",
        ".tsx",
        ".mjs",
        ".cjs",
        ".go",
        ".rs",
        ".java",
        ".kt",
        ".kts",
        ".rb",
        ".php",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".cs",
        ".swift",
        ".scala",
        ".sh",
    ]
)

# Change-surface scales: the value at which each part saturates at 10.
SURFACE_LINES_MAX = 1000
SURFACE_FILES_MAX = 20
SURFACE_SYMBOLS_MAX = 20

DESTRUCTIVE_SQL = re.compile(
    r"(?i)\b(?:drop\s+(?:table|column|index|database|schema)|truncate\s+table|delete\s+from"
    r"|alter\s+table|rename\s+column|drop_column|drop_table|remove_field|delete_model)\b"
)

# Operations kinds, most to least severe.
OPS_POINTS: dict[str, float] = {
    "infra": 7,
    "deployment": 7,
    "ci": 6,
    "dependencies": 5,
    "config": 3,
}


@dataclass(frozen=True)
class VerificationEvidence:
    """Test evidence for the head commit, e.g. from the Phase 6 tester."""

    ran: bool
    passed: int = 0
    failed: int = 0
    incomplete: bool = False

    def to_dict(self) -> dict[str, object]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class Factor:
    name: str
    score: float  # 0-10
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"name": self.name, "score": self.score, "reasons": list(self.reasons)}


@dataclass
class ChangeFacts:
    """What the factors look at, gathered once per (base, head)."""

    paths: list[str]  # head paths, plus base paths of deleted or renamed files
    added_files: list[str]
    removed_files: list[str]
    lines_added: int
    lines_removed: int
    symbols: list[str]  # changed symbols (full names)
    removed_symbols: list[str]
    in_degree: dict[str, int]  # distinct direct callers per changed symbol
    callers: dict[str, int]  # distinct transitive callers per changed symbol
    dangling: dict[str, int]  # removed symbols still called at head
    added_text: dict[str, str] = field(default_factory=dict)  # path -> added lines
    removed_text: dict[str, str] = field(default_factory=dict)  # path -> removed lines

    def to_dict(self) -> dict[str, object]:
        out = dict(self.__dict__)
        out.pop("added_text")
        out.pop("removed_text")
        return out


def gather(repo: Repo, base: str, head: str, cfg: RiskConfig) -> tuple[ChangeFacts, ImpactReport]:
    report = run_impact(repo, base, head, depth=cfg.reachability_depth)
    paths: set[str] = set()
    added: dict[str, str] = {}
    removed: dict[str, str] = {}
    n_add = n_del = 0
    for fc in report.files:
        paths.update(p for p in (fc.path, fc.old_path) if p)
        n_add += len(fc.head_lines)
        n_del += len(fc.removed_lines)
        if fc.path and fc.head_lines:
            added[fc.path] = _lines(repo.show(report.head, fc.path), fc.head_lines)
        if fc.old_path and fc.removed_lines:
            removed[fc.old_path] = _lines(repo.show(report.base, fc.old_path), fc.removed_lines)

    syms = report.changes.changed_symbols
    graph, depth = report.graph, cfg.reachability_depth
    names = sorted({s.full_name for s in syms})
    removed_syms = sorted({s.full_name for s in syms if s.change.value == "removed"})
    return (
        ChangeFacts(
            paths=sorted(paths),
            added_files=sorted(f.path for f in report.files if f.is_added),
            removed_files=sorted(f.old_path for f in report.files if f.is_removed),
            lines_added=n_add,
            lines_removed=n_del,
            symbols=names,
            removed_symbols=removed_syms,
            in_degree={n: graph.in_degree(n) for n in names},
            callers={
                n: len({cs.caller for cs in graph.transitive_callers(n, depth)}) for n in names
            },
            dangling={
                n: len(graph.callers_of(n))
                for n in removed_syms
                if graph.callers_of(n) and lookup_missing_method(graph, n)[0] is Lookup.ABSENT
            },
            added_text=added,
            removed_text=removed,
        ),
        report,
    )


def _lines(text: str | None, wanted: set[int]) -> str:
    if not text:
        return ""
    lines = text.splitlines()
    return "\n".join(lines[i - 1] for i in sorted(wanted) if 0 < i <= len(lines))


def _clamp(x: float) -> float:
    return round(max(0.0, min(10.0, x)), 2)


def _is_source(path: str, cfg: RiskConfig) -> bool:
    return PurePosixPath(path).suffix in SOURCE_EXTS and not glob_match(path, cfg.test_globs)


# --- factors ---------------------------------------------------------------------


def change_surface(f: ChangeFacts) -> Factor:
    lines = f.lines_added + f.lines_removed
    s_lines = 10 * min(1.0, math.log1p(lines) / math.log1p(SURFACE_LINES_MAX))
    s_files = 10 * min(1.0, len(f.paths) / SURFACE_FILES_MAX)
    s_syms = 10 * min(1.0, len(f.symbols) / SURFACE_SYMBOLS_MAX)
    score = 0.5 * s_lines + 0.25 * s_files + 0.25 * s_syms
    return Factor(
        "change_surface",
        _clamp(score),
        (
            f"{len(f.paths)} files, +{f.lines_added}/-{f.lines_removed} lines, "
            f"{len(f.symbols)} symbols changed",
        ),
    )


def blast_radius(f: ChangeFacts, cfg: RiskConfig) -> Factor:
    reasons: list[str] = []
    max_in = max(f.in_degree.values(), default=0)
    max_callers = max(f.callers.values(), default=0)
    score = 1.0 * max_in + 0.5 * max_callers
    trunk = sorted(n for n, d in f.in_degree.items() if d >= cfg.trunk_in_degree)
    if trunk:
        score = max(score, 7.0)
        reasons.append(f"trunk: {', '.join(trunk[:5])} (>= {cfg.trunk_in_degree} direct callers)")
    if max_in or max_callers:
        top = max(f.callers, key=lambda n: (f.callers[n], f.in_degree[n]))
        reasons.append(
            f"widest: {top} has {f.in_degree[top]} direct and {f.callers[top]} "
            f"transitive callers (depth {cfg.reachability_depth})"
        )
    elif f.symbols:
        reasons.append("leaf: no callers of the changed symbols")
    if f.dangling:
        score += 2
        reasons.append(
            "removed but still called: "
            + ", ".join(f"{n} ({c})" for n, c in sorted(f.dangling.items()))
        )
    unknown = sorted(p for p in f.paths if _is_source(p, cfg) and not p.endswith((".py", ".pyi")))
    if unknown:
        score = max(score, 3.0)
        reasons.append(
            f"call graph is Python-only; blast radius unknown for {len(unknown)} file(s)"
        )
    return Factor("blast_radius", _clamp(score), tuple(reasons) or ("no code symbols changed",))


def reversibility(f: ChangeFacts, cfg: RiskConfig) -> Factor:
    if not f.paths:
        return Factor("reversibility", 0.0, ("empty change",))
    score, reasons = 1.0, ["code changes revert cleanly by default"]
    migrations = [p for p in f.paths if glob_match(p, cfg.block_globs.get("migrations", []))]
    if migrations:
        score = max(score, 7.0)
        reasons.append(f"schema or data migration: {', '.join(migrations[:5])}")
    destructive = sorted(
        {m.group(0).lower() for t in f.added_text.values() for m in DESTRUCTIVE_SQL.finditer(t)}
    )
    if destructive:
        score += 3
        reasons.append(f"destructive data statements: {', '.join(destructive[:5])}")
    if f.removed_files:
        score += 1
        reasons.append(f"{len(f.removed_files)} file(s) deleted")
    if f.removed_symbols:
        score += 1
        reasons.append(f"{len(f.removed_symbols)} symbol(s) removed")
    flags = _flag_hits(f, cfg)
    if flags:
        if migrations or destructive:
            reasons.append("feature flag present, but a flag does not undo data changes")
        else:
            score -= 2
            reasons.append(f"behind a default-off feature flag ({flags[0]})")
    return Factor("reversibility", _clamp(score), tuple(reasons))


def _flag_hits(f: ChangeFacts, cfg: RiskConfig) -> list[str]:
    pats = [re.compile(p) for p in cfg.flag_patterns]
    hits: list[str] = []
    for path, text in sorted(f.added_text.items()):
        for p in pats:
            m = p.search(text)
            if m:
                hits.append(f"{path}: {m.group(0).strip()[:80]}")
                break
    return hits


def data_security(f: ChangeFacts, cfg: RiskConfig) -> Factor:
    """Per class (auth, secrets, crypto, pii): path hit 4, symbol hit 3, content hit 2."""
    reasons: list[str] = []
    score = 0.0
    for cls, pat in cfg.security.items():
        rx = re.compile(pat)
        best, why = 0.0, ""
        if p := next((p for p in f.paths if rx.search(p.lower())), None):
            best, why = 4.0, f"path {p}"
        elif s := next((s for s in f.symbols if rx.search(s.lower())), None):
            best, why = 3.0, f"symbol {s}"
        else:
            texts = sorted(f.added_text.items()) + sorted(f.removed_text.items())
            for path, text in texts:
                m = rx.search(text.lower())
                if m:
                    best, why = 2.0, f"'{m.group(0)}' in changed lines of {path}"
                    break
        if best:
            score += best
            reasons.append(f"{cls}: {why}")
    return Factor(
        "data_security", _clamp(score), tuple(reasons) or ("no security-sensitive paths or code",)
    )


def operations(f: ChangeFacts, cfg: RiskConfig) -> Factor:
    kinds: dict[str, list[str]] = {}
    for path in f.paths:
        for kind, globs in cfg.ops.items():
            if glob_match(path, globs):
                kinds.setdefault(kind, []).append(path)
                break  # one kind per path, first (most specific) wins
    if not kinds:
        return Factor("operations", 0.0, ("no config, deployment, infra or dependency files",))
    points = sorted((OPS_POINTS.get(k, 4.0) for k in kinds), reverse=True)
    score = points[0] + (len(points) - 1)
    reasons = tuple(f"{k}: {', '.join(sorted(v)[:5])}" for k, v in sorted(kinds.items()))
    return Factor("operations", _clamp(score), reasons)


def verification_gap(
    f: ChangeFacts, cfg: RiskConfig, evidence: VerificationEvidence | None
) -> Factor:
    head_paths = [p for p in f.paths if p not in f.removed_files]
    sources = [p for p in head_paths if _is_source(p, cfg)]
    tests = [p for p in head_paths if glob_match(p, cfg.test_globs)]
    if not sources:
        return Factor("verification_gap", 0.0, ("no source files changed",))
    uncovered = [
        s for s in sources if not any(PurePosixPath(s).stem.lower() in t.lower() for t in tests)
    ]
    reasons: list[str] = []
    if uncovered:
        score = 3 + 1.5 * len(uncovered)
        reasons.append(
            f"{len(uncovered)} source file(s) changed without a matching test change: "
            + ", ".join(uncovered[:5])
        )
    else:
        score = 1.0
        reasons.append("every changed source file has a matching test change")
    if evidence is None:
        score += 2
        reasons.append("no test evidence supplied")
    elif not evidence.ran or evidence.incomplete:
        score += 2
        reasons.append("tester did not complete")
    elif evidence.failed:
        score += 4
        reasons.append(f"tester: {evidence.failed} failing, {evidence.passed} passing")
    elif evidence.passed:
        score -= 2
        reasons.append(f"tester: {evidence.passed} passing, none failing")
    return Factor("verification_gap", _clamp(score), tuple(reasons))


def score_factors(
    f: ChangeFacts, cfg: RiskConfig, evidence: VerificationEvidence | None = None
) -> list[Factor]:
    return [
        change_surface(f),
        blast_radius(f, cfg),
        reversibility(f, cfg),
        data_security(f, cfg),
        operations(f, cfg),
        verification_gap(f, cfg, evidence),
    ]


def total(factors: list[Factor], cfg: RiskConfig) -> float:
    return round(sum(fc.score * cfg.weights[fc.name] for fc in factors), 1)

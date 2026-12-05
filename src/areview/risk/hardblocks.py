"""Hard blocks (spec §7.3): areas that always need a human, whatever the score.

An area triggers when a changed path matches one of its globs, or when a
changed symbol is called (transitively, up to `reachability_depth` hops) by
code that lives in the area: a helper used by auth code is auth code.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache

from areview.impact.callgraph import CallGraph
from areview.risk import RiskConfig


@lru_cache(maxsize=4096)
def _glob_re(pattern: str) -> re.Pattern[str]:
    """`**/` spans zero or more directories, `**` anything, `*` and `?` stay in one segment."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.IGNORECASE)


def glob_match(path: str, patterns: Iterable[str]) -> str | None:
    """The first pattern matching `path`, or None."""
    for p in patterns:
        if _glob_re(p).match(path):
            return p
    return None


@dataclass(frozen=True)
class HardBlock:
    area: str
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {"area": self.area, "reasons": list(self.reasons)}


def detect(
    paths: Iterable[str],
    symbols: Iterable[str],
    graph: CallGraph | None,
    cfg: RiskConfig,
) -> list[HardBlock]:
    """Hard-blocked areas for a change, each with the reasons it triggered."""
    areas = cfg.block_globs
    reasons: dict[str, list[str]] = {}

    for path in sorted(set(paths)):
        for area, globs in areas.items():
            g = glob_match(path, globs)
            if g:
                reasons.setdefault(area, []).append(f"{path} matches {g}")

    if graph is not None and cfg.reachability_depth > 0:
        for sym in sorted(set(symbols)):
            hit: set[tuple[str, str]] = set()
            for site in graph.transitive_callers(sym, cfg.reachability_depth):
                for area, globs in areas.items():
                    if (area, site.caller) in hit or not glob_match(site.file, globs):
                        continue
                    hit.add((area, site.caller))
                    reasons.setdefault(area, []).append(
                        f"{sym} is reachable from {site.caller} ({site.file}:{site.line})"
                    )

    return [HardBlock(a, tuple(reasons[a])) for a in areas if a in reasons]

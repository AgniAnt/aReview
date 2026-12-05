"""Build wiki entries from the call graph (spec §2.4).

`Crawler.crawl` covers every Python file at a commit; `Crawler.refresh` rewrites
only the given paths (merge to main). Both build the whole-repo call graph,
because a symbol's callers live in other files.

Purpose summaries come from the cheap model when one is given, in batches,
under a call budget. Source goes to the model wrapped as untrusted and the
answer comes back through a strict terminal tool. When there is no model, the
budget is spent, or a call fails, the purpose falls back to the first docstring
line, else the signature. The wiki is context, not a review, so a model failure
here degrades the summary instead of failing anything.
"""

from __future__ import annotations

import ast
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from areview.context.untrusted import UNTRUSTED_PREAMBLE, wrap
from areview.impact.callgraph import CallGraph, build_call_graph
from areview.impact.git import Repo
from areview.impact.pyast import Definition, SymbolKind, module_name
from areview.llm.base import LLM, LLMError, StageConfig, Tier, ToolSpec, strict_object
from areview.wiki.model import FILE, PurposeSource, WikiEntry
from areview.wiki.store import RefreshRevision, WikiStore

MAX_LIST = 50  # callers/callees kept per entry
MAX_PURPOSE = 240
SNIPPET_LINES = 60

STAGE = StageConfig("wiki_purpose", Tier.CHEAP, effort=None, max_turns=2)

SYSTEM = (
    "You write one-sentence purpose summaries for a code wiki. For each listed symbol, "
    "say what it does and what it is for, in at most 25 words, from its source alone. "
    "Do not speculate about bugs. " + UNTRUSTED_PREAMBLE
)

TERMINAL = ToolSpec(
    "record_purposes",
    "Record one purpose summary per listed symbol.",
    strict_object(
        {
            "purposes": {
                "type": "array",
                "items": strict_object(
                    {
                        "symbol": {"type": "string", "description": "the key exactly as listed"},
                        "purpose": {"type": "string"},
                    }
                ),
            }
        }
    ),
)


@dataclass(frozen=True)
class CrawlConfig:
    batch_size: int = 20  # symbols per model call
    max_model_calls: int = 50  # per crawl or refresh; the rest use the fallback
    max_snippet_chars: int = 3000


@dataclass
class CrawlStats:
    files: int = 0
    entries: int = 0
    model_calls: int = 0
    model_purposes: int = 0
    fallback_purposes: int = 0
    removed_paths: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class _Item:
    entry: WikiEntry
    snippet: str


class Crawler:
    def __init__(
        self, wiki: WikiStore, llm: LLM | None = None, config: CrawlConfig | None = None
    ) -> None:
        self.wiki = wiki
        self.llm = llm
        self.config = config or CrawlConfig()

    def crawl(
        self, repo: Repo, name: str, ref: str = "HEAD", *, revision: RefreshRevision | None = None
    ) -> CrawlStats:
        """Full crawl: every Python file at `ref`; paths no longer present are dropped."""
        sha = repo.resolve(ref)
        py = [p for p in repo.ls_files(sha) if p.endswith(".py")]
        current = set(py)
        stale = [p for p in self.wiki.paths(name) if p not in current]
        stats = self._build(repo, name, sha, py, stale, revision)
        stats.removed_paths = len(stale)
        return stats

    def refresh(
        self,
        repo: Repo,
        name: str,
        ref: str,
        paths: list[str],
        *,
        revision: RefreshRevision | None = None,
    ) -> CrawlStats:
        """Rewrite entries for `paths` only. Deleted or non-Python paths lose their entries."""
        sha = repo.resolve(ref)
        present = set(repo.ls_files(sha))
        targets = [p for p in dict.fromkeys(paths) if p.endswith(".py") and p in present]
        target_paths = set(targets)
        gone = [p for p in dict.fromkeys(paths) if p not in target_paths]
        stats = self._build(repo, name, sha, targets, gone, revision)
        stats.removed_paths = len([p for p in gone if p.endswith(".py")])
        return stats

    # --- internals -----------------------------------------------------------

    def _build(
        self,
        repo: Repo,
        name: str,
        sha: str,
        targets: list[str],
        drop: list[str],
        revision: RefreshRevision | None,
    ) -> CrawlStats:
        stats = CrawlStats(files=len(targets))
        items: list[_Item] = []
        if targets:
            graph = build_call_graph(repo, sha)
            changed = set(targets)
            stats.errors.extend(f"{p}: {e}" for p, e in graph.parse_errors.items() if p in changed)
            items = _items(repo, name, sha, graph, targets, self.config.max_snippet_chars)
        self._summarize(items, stats)
        entries = [it.entry for it in items]
        self.wiki.replace_paths(name, [*targets, *drop], entries, head=sha, revision=revision)
        stats.entries = len(entries)
        return stats

    def _summarize(self, items: list[_Item], stats: CrawlStats) -> None:
        if self.llm is None:
            stats.fallback_purposes = len(items)
            return
        size = max(self.config.batch_size, 1)
        for i in range(0, len(items), size):
            batch = items[i : i + size]
            if stats.model_calls >= self.config.max_model_calls:
                stats.fallback_purposes += len(items) - i
                stats.errors.append(f"model budget spent; {len(items) - i} purposes use fallback")
                return
            stats.model_calls += 1
            try:
                got = self._ask(batch)
            except LLMError as e:
                stats.errors.append(f"purpose batch {i // size}: {type(e).__name__}: {e}")
                got = {}
            for it in batch:
                text = got.get(it.entry.purpose_key)
                if text:
                    it.entry.purpose = text
                    it.entry.purpose_source = PurposeSource.MODEL
                    stats.model_purposes += 1
                else:
                    stats.fallback_purposes += 1

    def _ask(self, batch: list[_Item]) -> dict[str, str]:
        assert self.llm is not None
        user = purpose_prompt((it.entry, it.snippet) for it in batch)
        out = self.llm.run_tool_loop(STAGE, SYSTEM, user, [], TERMINAL)
        return purpose_answers(out, {it.entry.purpose_key for it in batch})


def purpose_prompt(items: Iterable[tuple[WikiEntry, str]]) -> str:
    return "Symbols:\n\n" + "\n\n".join(
        wrap("wiki source", f"key: {entry.purpose_key} ({entry.kind})\n{snippet}")
        for entry, snippet in items
    )


def purpose_answers(out: dict[str, Any], keys: set[str]) -> dict[str, str]:
    got: dict[str, str] = {}
    rows = out.get("purposes")
    if not isinstance(rows, list):
        return got
    for row in rows:
        if not isinstance(row, dict):
            continue
        key, purpose = row.get("symbol"), row.get("purpose")
        if isinstance(key, str) and key in keys and isinstance(purpose, str):
            text = " ".join(purpose.split())
            if text:
                got[key] = text[:MAX_PURPOSE]
    return got


def _items(
    repo: Repo, name: str, sha: str, graph: CallGraph, targets: list[str], max_chars: int
) -> list[_Item]:
    by_file: dict[str, list[Definition]] = defaultdict(list)
    for d in graph.definitions.values():
        by_file[d.file].append(d)
    callees: dict[str, set[str]] = defaultdict(set)  # caller full name -> callees
    module_callees: dict[str, set[str]] = defaultdict(set)  # file -> module-level callees
    for cs in graph.call_sites:
        if not cs.resolved:
            continue
        if cs.caller == "<module>":
            module_callees[cs.file].add(cs.callee)
        else:
            callees[cs.caller].add(cs.callee)

    now = time.time()
    items: list[_Item] = []
    for path in targets:
        src = repo.show(sha, path)
        if src is None:
            continue
        lines = src.splitlines()
        defs = sorted(by_file.get(path, []), key=lambda d: d.start)
        own = {d.full_name for d in defs}
        file_callers: set[str] = set()
        file_callees: set[str] = set(module_callees.get(path, set()))
        for d in defs:
            callers = _callers(graph, d)
            file_callers |= {c for c in callers if c not in own}
            file_callees |= {c for c in callees.get(d.full_name, set()) if c not in own}
            entry = WikiEntry(
                repo=name,
                path=path,
                symbol=d.qualname,
                kind=d.kind.value,
                purpose=fallback_purpose(d),
                purpose_source=PurposeSource.FALLBACK,
                callees=sorted(callees.get(d.full_name, set()))[:MAX_LIST],
                callers=sorted(callers)[:MAX_LIST],
                in_degree=len(callers),
                source_commit=sha,
                updated_at=now,
                start_line=d.start,
                end_line=d.end,
            )
            snippet = "\n".join(lines[d.start - 1 : min(d.end, d.start + SNIPPET_LINES - 1)])
            items.append(_Item(entry, snippet[:max_chars]))
        file_entry = WikiEntry(
            repo=name,
            path=path,
            symbol=FILE,
            kind="file",
            purpose=_module_purpose(src, path),
            purpose_source=PurposeSource.FALLBACK,
            callees=sorted(file_callees)[:MAX_LIST],
            callers=sorted(file_callers)[:MAX_LIST],
            in_degree=len(file_callers),
            source_commit=sha,
            updated_at=now,
            start_line=1 if lines else 0,
            end_line=len(lines),
        )
        snippet = "\n".join(lines[:SNIPPET_LINES])
        items.append(_Item(file_entry, snippet[:max_chars]))
    return items


def _callers(graph: CallGraph, d: Definition) -> set[str]:
    """Distinct calling definitions. Constructor calls resolve to `__init__`, so a class
    counts the callers of its `__init__` too. Module-level calls count per file."""
    names = [d.full_name]
    if d.kind is SymbolKind.CLASS:
        names.append(f"{d.full_name}.__init__")
    out: set[str] = set()
    for n in names:
        for cs in graph.callers_of(n):
            out.add(cs.caller if cs.caller != "<module>" else f"{module_name(cs.file)}.<module>")
    return out


def fallback_purpose(d: Definition) -> str:
    """First docstring line, else the signature."""
    doc = ast.get_docstring(d.node)
    if doc and doc.strip():
        return doc.strip().splitlines()[0][:MAX_PURPOSE]
    node = d.node
    if isinstance(node, ast.ClassDef):
        bases = ", ".join(ast.unparse(b) for b in node.bases)
        return f"class {node.name}({bases})" if bases else f"class {node.name}"
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    ret = f" -> {ast.unparse(node.returns)}" if node.returns else ""
    return f"{prefix} {node.name}({ast.unparse(node.args)}){ret}"[:MAX_PURPOSE]


def _module_purpose(src: str, path: str) -> str:
    try:
        doc = ast.get_docstring(ast.parse(src))
    except SyntaxError:
        doc = None
    if doc and doc.strip():
        return doc.strip().splitlines()[0][:MAX_PURPOSE]
    return f"module {module_name(path) or path}"

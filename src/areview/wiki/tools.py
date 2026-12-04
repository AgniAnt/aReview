"""Wiki tools for the review agent (spec §2.4 rev 2: tools, not pre-stuffed context).

    wiki = WikiStore(store)
    opts = ReviewOptions(
        extra_tools=WikiTools(wiki, "owner/name").specs(),
        extra_context=gotchas_context(wiki, "owner/name", changed_paths),
    )

All wiki text is untrusted (D5): it is derived from repository source, commit
messages, and incident write-ups. Tool results are wrapped here; the gotchas
block is plain text because `review` wraps every `extra_context` item itself.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from areview import config
from areview.context.untrusted import wrap
from areview.impact.pyast import module_name
from areview.llm.base import ToolSpec, strict_object
from areview.store import Store
from areview.wiki import load_wiki_config
from areview.wiki.incidents import derive_gotchas, review_md
from areview.wiki.mcp_client import MCPContext
from areview.wiki.model import FILE, HistoryItem, HistoryKind, PurposeSource, WikiEntry
from areview.wiki.store import WikiStore

GOTCHAS_TITLE = "Known incident patterns (living wiki)"
MAX_HINTS = 15
MAX_HISTORY = 20
MAX_SNAPSHOT_BYTES = 512_000
MAX_SNAPSHOT_PATHS = 64
MAX_SNAPSHOT_ENTRIES_PER_PATH = 48
log = logging.getLogger(__name__)

_PATTERN_NOTE = (
    "If a candidate bug repeats a recorded bug, revert, or incident pattern, report it with "
    "category known-incident-pattern and cite the record (ref, title) in the evidence. A "
    "record is history, not proof: the bug must still be shown in this diff."
)


@dataclass
class WikiTools:
    wiki: WikiStore
    repo: str

    def lookup(self, args: dict[str, Any]) -> str:
        path = str(args["path"])
        symbol = args.get("symbol") or FILE
        e = self.wiki.entry(self.repo, path, str(symbol))
        if e is None:
            return wrap("wiki lookup", self._missing(path, str(symbol)))
        return wrap(f"wiki:{path}::{symbol or '<file>'}", json.dumps(e.to_dict(), indent=1))

    def history(self, args: dict[str, Any]) -> str:
        path = str(args["path"])
        items = self.wiki.history(self.repo, path)
        if not items:
            return wrap("wiki history", f"no recorded bugs, reverts, or incidents for '{path}'")
        body = {
            "path": path,
            "records": [h.to_dict() for h in items[:MAX_HISTORY]],
            "total": len(items),
            "gotchas": derive_gotchas(items).get(path, []),
        }
        return wrap(f"wiki-history:{path}", json.dumps(body, indent=1))

    def _missing(self, path: str, symbol: str) -> str:
        symbols = self.wiki.symbols(self.repo, path)
        if symbols:
            return f"no wiki entry for symbol '{symbol}' in '{path}'. Known symbols: " + ", ".join(
                symbols[:MAX_HINTS]
            )
        base = path.rsplit("/", 1)[-1]
        near = [p for p in self.wiki.paths(self.repo) if p.endswith("/" + base) or p == base]
        hint = f" Did you mean: {', '.join(near[:MAX_HINTS])}?" if near else ""
        return f"no wiki entry for '{path}' (not crawled, or not a Python file).{hint}"

    def specs(self) -> list[ToolSpec]:
        return [
            ToolSpec(
                "wiki_lookup",
                "Living-wiki entry for a file (symbol null) or a symbol (module-local name, "
                "e.g. 'Cart.total'): purpose, callers, callees, in_degree (how many places "
                "depend on it), and its past bugs, reverts, and incidents. " + _PATTERN_NOTE,
                strict_object(
                    {
                        "path": {"type": "string", "description": "repo-relative file path"},
                        "symbol": {"type": ["string", "null"]},
                    }
                ),
                self.lookup,
            ),
            ToolSpec(
                "wiki_history",
                "Past bugs, reverts, and incidents recorded for a file, newest first, with "
                "the gotcha rules derived from them. " + _PATTERN_NOTE,
                strict_object(
                    {"path": {"type": "string", "description": "repo-relative file path"}}
                ),
                self.history,
            ),
        ]


def gotchas_for(wiki: WikiStore, repo: str, changed_paths: list[str] | set[str]) -> str:
    """Gotchas for the changed paths as `review.md`-style sections; empty when none."""
    by_path = wiki.history_for(repo, sorted(changed_paths))
    items = [h for hs in by_path.values() for h in hs]
    return review_md(derive_gotchas(items))


def gotchas_context(
    wiki: WikiStore, repo: str, changed_paths: list[str] | set[str]
) -> list[tuple[str, str]]:
    """`ReviewOptions.extra_context` items: the gotchas block, or nothing."""
    text = gotchas_for(wiki, repo, changed_paths)
    return [(GOTCHAS_TITLE, text)] if text else []


def configured_readonly_tools(
    config_path: Path, repo: str, db_path: Path | None = None
) -> list[ToolSpec]:
    """Local review context from an explicitly selected, operator-owned config."""
    if not config_path.is_file():
        raise ValueError(f"wiki configuration does not exist: {config_path}")
    raw = config.load(config_path)
    cfg = load_wiki_config(raw)
    tools: list[ToolSpec] = []
    if cfg.enabled:
        db = db_path or os.environ.get("AREVIEW_DB") or raw.get("github", {}).get("db_path")
        tools.extend(WikiTools(WikiStore(Store(db or "var/areview.db")), repo).specs())
    context = MCPContext(cfg.mcp)
    tools.extend(context.tools())
    for problem in context.problems:
        log.warning("MCP context: %s", problem)
    return tools


def write_review_snapshot(source: WikiStore, repo: str, changed_paths: set[str], out: Path) -> None:
    """Write only this repository's changed paths and their direct dependency context."""
    paths = sorted(changed_paths)[:MAX_SNAPSHOT_PATHS]
    modules = {module_name(path): path for path in source.paths(repo) if path.endswith(".py")}
    dependencies: set[str] = set()
    for path in paths:
        file_rows = source.entries(repo, path, limit=1)
        if not file_rows or file_rows[0].symbol != FILE:
            continue
        for target in [*file_rows[0].callers, *file_rows[0].callees]:
            parts = target.split(".")
            for length in range(len(parts), 0, -1):
                if related := modules.get(".".join(parts[:length])):
                    dependencies.add(related)
                    break
    paths.extend(sorted(dependencies.difference(paths))[: MAX_SNAPSHOT_PATHS - len(paths)])

    header = b'{"repo":' + json.dumps(repo).encode() + b',"records":['
    remaining = MAX_SNAPSHOT_BYTES - len(header) - len(b"]}")
    records: list[bytes] = []
    for path in paths:
        entries = [
            ("entry", asdict(e))
            for e in source.entries(repo, path, limit=MAX_SNAPSHOT_ENTRIES_PER_PATH)
        ]
        history = [("history", h.to_dict()) for h in source.history(repo, path, limit=MAX_HISTORY)]
        for record in [*history, *entries]:
            data = json.dumps(record, separators=(",", ":")).encode()
            cost = len(data) + bool(records)
            if cost <= remaining:
                records.append(data)
                remaining -= cost
    out.write_bytes(header + b",".join(records) + b"]}")


def snapshot_tools(path: Path, repo: str) -> list[ToolSpec]:
    """Rehydrate the bounded snapshot in memory without writing to its mounted path."""
    with path.open("rb") as f:
        data = f.read(MAX_SNAPSHOT_BYTES + 1)
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise ValueError("wiki snapshot is too large")
    snapshot = json.loads(data)
    if snapshot["repo"] != repo:
        raise ValueError("wiki snapshot repository does not match review repository")
    wiki = WikiStore(Store(":memory:"))
    entries: list[WikiEntry] = []
    history: list[HistoryItem] = []
    for kind, row in snapshot["records"]:
        if row["repo"] != repo:
            raise ValueError("wiki snapshot contains a different repository")
        if kind == "entry":
            entries.append(
                WikiEntry(**{**row, "purpose_source": PurposeSource(row["purpose_source"])})
            )
        elif kind == "history":
            history.append(HistoryItem(**{**row, "kind": HistoryKind(row["kind"])}))
        else:
            raise ValueError(f"unknown wiki snapshot record type {kind!r}")
    wiki.upsert(entries)
    wiki.add_history(history)
    return WikiTools(wiki, repo).specs()

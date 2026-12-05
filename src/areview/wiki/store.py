"""Wiki persistence in the shared `Store` (tables `wiki_entries`, `wiki_incidents`)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from areview.store import Store
from areview.wiki.model import FILE, HistoryItem, HistoryKind, PurposeSource, WikiEntry, gotcha

DDL = [
    """
    CREATE TABLE IF NOT EXISTS wiki_entries (
        repo TEXT NOT NULL,
        path TEXT NOT NULL,
        symbol TEXT NOT NULL,          -- '' for the file-level entry
        kind TEXT NOT NULL,
        purpose TEXT NOT NULL,
        purpose_source TEXT NOT NULL,  -- model|fallback
        callees TEXT NOT NULL,         -- JSON list
        callers TEXT NOT NULL,         -- JSON list
        in_degree INTEGER NOT NULL,
        start_line INTEGER NOT NULL DEFAULT 0,
        end_line INTEGER NOT NULL DEFAULT 0,
        source_commit TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (repo, path, symbol)
    )""",
    """
    CREATE TABLE IF NOT EXISTS wiki_incidents (
        repo TEXT NOT NULL,
        path TEXT NOT NULL,
        symbol TEXT NOT NULL,
        kind TEXT NOT NULL,            -- bug|revert|incident
        ref TEXT NOT NULL,
        title TEXT NOT NULL,
        date TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        link TEXT NOT NULL DEFAULT '',
        category TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (repo, path, symbol, kind, ref)
    )""",
    "CREATE INDEX IF NOT EXISTS wiki_incidents_path ON wiki_incidents(repo, path)",
    """CREATE TABLE IF NOT EXISTS wiki_refresh_state (
        repo TEXT PRIMARY KEY,
        head_sha TEXT NOT NULL,
        job_id INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS wiki_batches (
        batch_id TEXT PRIMARY KEY,
        repo TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        requests TEXT NOT NULL
    )""",
]

MAX_GOTCHAS_PER_PATH = 5


@dataclass(frozen=True)
class RefreshRevision:
    job_id: int
    previous: int | None


class RefreshChanged(RuntimeError):
    """Another refresh committed while this one was building."""


@dataclass(frozen=True)
class BatchManifest:
    repo: str
    head_sha: str
    requests: dict[str, list[str]]  # provider request IDs to requested purpose keys


class WikiStore:
    def __init__(self, store: Store) -> None:
        self.store = store
        store.ensure(DDL)

    # --- entries ---------------------------------------------------------------

    def upsert(self, entries: Iterable[WikiEntry]) -> int:
        with self.store.tx() as c:
            return _write(c, entries)

    def replace_paths(
        self,
        repo: str,
        paths: Iterable[str],
        entries: list[WikiEntry],
        *,
        head: str = "",
        revision: RefreshRevision | None = None,
    ) -> None:
        """Drop every entry under `paths` and write `entries` (removed symbols disappear)."""
        with self.store.tx() as c:
            if revision is not None:
                row = c.execute(
                    "SELECT job_id FROM wiki_refresh_state WHERE repo=?", (repo,)
                ).fetchone()
                current = row["job_id"] if row is not None else None
                if current != revision.previous:
                    raise RefreshChanged(repo)
                c.execute(
                    "INSERT INTO wiki_refresh_state (repo, head_sha, job_id) VALUES (?,?,?) "
                    "ON CONFLICT(repo) DO UPDATE SET head_sha=excluded.head_sha, job_id=excluded.job_id",
                    (repo, head, revision.job_id),
                )
            for p in paths:
                c.execute("DELETE FROM wiki_entries WHERE repo=? AND path=?", (repo, p))
            _write(c, entries)

    def refresh_head(self, repo: str) -> tuple[str, int] | None:
        rows = self.store.query(
            "SELECT head_sha, job_id FROM wiki_refresh_state WHERE repo=?", (repo,)
        )
        return (rows[0]["head_sha"], rows[0]["job_id"]) if rows else None

    def entry(self, repo: str, path: str, symbol: str = FILE) -> WikiEntry | None:
        rows = self.store.query(
            "SELECT * FROM wiki_entries WHERE repo=? AND path=? AND symbol=?", (repo, path, symbol)
        )
        if not rows:
            return None
        e = _entry(rows[0])
        e.history = [
            h for h in self.history(repo, path) if symbol == FILE or h.symbol in (symbol, FILE)
        ]
        e.gotchas = _gotchas(e.history)
        return e

    def entries(self, repo: str, path: str | None = None, *, limit: int = -1) -> list[WikiEntry]:
        if path is None:
            rows = self.store.query(
                "SELECT * FROM wiki_entries WHERE repo=? ORDER BY path, symbol LIMIT ?",
                (repo, limit),
            )
        else:
            rows = self.store.query(
                "SELECT * FROM wiki_entries WHERE repo=? AND path=? ORDER BY symbol LIMIT ?",
                (repo, path, limit),
            )
        return [_entry(r) for r in rows]

    def symbols(self, repo: str, path: str) -> list[str]:
        rows = self.store.query(
            "SELECT symbol FROM wiki_entries WHERE repo=? AND path=? AND symbol != '' "
            "ORDER BY symbol",
            (repo, path),
        )
        return [r["symbol"] for r in rows]

    def paths(self, repo: str) -> list[str]:
        rows = self.store.query(
            "SELECT DISTINCT path FROM wiki_entries WHERE repo=? ORDER BY path", (repo,)
        )
        return [r["path"] for r in rows]

    def unsummarized(self, repo: str, head: str, limit: int) -> list[WikiEntry]:
        rows = self.store.query(
            "SELECT * FROM wiki_entries WHERE repo=? AND source_commit=? AND purpose_source=? "
            "ORDER BY path, symbol LIMIT ?",
            (repo, head, PurposeSource.FALLBACK.value, limit),
        )
        return [_entry(r) for r in rows]

    def save_batch(self, batch_id: str, manifest: BatchManifest) -> None:
        self.store.execute(
            "INSERT INTO wiki_batches VALUES (?,?,?,?)",
            (batch_id, manifest.repo, manifest.head_sha, json.dumps(manifest.requests)),
        )

    def batch(self, batch_id: str) -> BatchManifest | None:
        rows = self.store.query("SELECT * FROM wiki_batches WHERE batch_id=?", (batch_id,))
        if not rows:
            return None
        row = rows[0]
        return BatchManifest(row["repo"], row["head_sha"], json.loads(row["requests"]))

    def apply_purposes(self, manifest: BatchManifest, purposes: dict[str, str]) -> int:
        count = 0
        with self.store.tx() as c:
            for key, purpose in purposes.items():
                path, _, symbol = key.rpartition("::")
                cur = c.execute(
                    "UPDATE wiki_entries SET purpose=?, purpose_source=? "
                    "WHERE repo=? AND path=? AND symbol=? AND source_commit=? AND purpose_source=?",
                    (
                        purpose,
                        PurposeSource.MODEL.value,
                        manifest.repo,
                        path,
                        FILE if symbol == "<file>" else symbol,
                        manifest.head_sha,
                        PurposeSource.FALLBACK.value,
                    ),
                )
                count += cur.rowcount
        return count

    # --- history ---------------------------------------------------------------

    def add_history(self, items: Iterable[HistoryItem]) -> int:
        """Insert or update history items; re-ingesting the same ref is idempotent."""
        n = 0
        with self.store.tx() as c:
            for h in items:
                c.execute(
                    "INSERT OR REPLACE INTO wiki_incidents (repo, path, symbol, kind, ref, title, "
                    "date, description, link, category) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        h.repo,
                        h.path,
                        h.symbol,
                        h.kind.value,
                        h.ref,
                        h.title,
                        h.date,
                        h.description,
                        h.link,
                        h.category,
                    ),
                )
                n += 1
        return n

    def history(self, repo: str, path: str, *, limit: int = -1) -> list[HistoryItem]:
        rows = self.store.query(
            "SELECT * FROM wiki_incidents WHERE repo=? AND path=? ORDER BY date DESC, ref LIMIT ?",
            (repo, path, limit),
        )
        return [_history(r) for r in rows]

    def history_for(self, repo: str, paths: Iterable[str]) -> dict[str, list[HistoryItem]]:
        return {p: h for p in dict.fromkeys(paths) if (h := self.history(repo, p))}


def _write(c: sqlite3.Connection, entries: Iterable[WikiEntry]) -> int:
    n = 0
    for e in entries:
        c.execute(
            "INSERT OR REPLACE INTO wiki_entries (repo, path, symbol, kind, purpose, "
            "purpose_source, callees, callers, in_degree, start_line, end_line, "
            "source_commit, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                e.repo,
                e.path,
                e.symbol,
                e.kind,
                e.purpose,
                e.purpose_source.value,
                json.dumps(e.callees),
                json.dumps(e.callers),
                e.in_degree,
                e.start_line,
                e.end_line,
                e.source_commit,
                e.updated_at,
            ),
        )
        n += 1
    return n


def _gotchas(items: list[HistoryItem]) -> list[str]:
    return list(dict.fromkeys(gotcha(h) for h in items))[:MAX_GOTCHAS_PER_PATH]


def _entry(r: sqlite3.Row) -> WikiEntry:
    return WikiEntry(
        repo=r["repo"],
        path=r["path"],
        symbol=r["symbol"],
        kind=r["kind"],
        purpose=r["purpose"],
        purpose_source=PurposeSource(r["purpose_source"]),
        callees=json.loads(r["callees"]),
        callers=json.loads(r["callers"]),
        in_degree=r["in_degree"],
        source_commit=r["source_commit"],
        updated_at=r["updated_at"],
        start_line=r["start_line"],
        end_line=r["end_line"],
    )


def _history(r: sqlite3.Row) -> HistoryItem:
    return HistoryItem(
        repo=r["repo"],
        path=r["path"],
        symbol=r["symbol"],
        kind=HistoryKind(r["kind"]),
        ref=r["ref"],
        title=r["title"],
        date=r["date"],
        description=r["description"],
        link=r["link"],
        category=r["category"],
    )

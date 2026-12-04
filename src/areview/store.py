"""Durable state (plan §6, §7, §10): jobs, reviews, and the findings ledger.

SQLite for now (one file, no service); the schema is plain SQL so it moves to
Postgres without changes in callers. Each phase module that needs its own
tables calls `Store.ensure(ddl)` once at startup.

Thread-safety: one connection per Store, guarded by a lock. Workers in
separate processes each open their own Store on the same file (WAL mode).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from areview.schema.ledger import Disposition, LedgerEntry

CORE_DDL = [
    """
    CREATE TABLE IF NOT EXISTS jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,            -- owner/name
        pr INTEGER NOT NULL,
        head_sha TEXT NOT NULL,
        base_sha TEXT NOT NULL,
        installation_id INTEGER,
        kind TEXT NOT NULL DEFAULT 'review',
        status TEXT NOT NULL DEFAULT 'queued',  -- queued|running|done|failed|superseded
        attempts INTEGER NOT NULL DEFAULT 0,
        payload TEXT NOT NULL DEFAULT '{}',
        error TEXT,
        created REAL NOT NULL,
        updated REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created)",
    """
    CREATE TABLE IF NOT EXISTS deliveries (
        id TEXT PRIMARY KEY,           -- X-GitHub-Delivery, for dedupe
        event TEXT NOT NULL,
        received REAL NOT NULL
    )""",
    """
    CREATE TABLE IF NOT EXISTS reviews (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        pr INTEGER NOT NULL,
        round INTEGER NOT NULL,
        base_sha TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        status TEXT NOT NULL,          -- complete|incomplete|skipped
        result TEXT NOT NULL,          -- result JSON
        usage TEXT NOT NULL DEFAULT '{}',
        posted INTEGER NOT NULL DEFAULT 0,  -- 1 if comments were posted (not shadow)
        created REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS reviews_pr ON reviews(repo, pr, created)",
    """
    CREATE TABLE IF NOT EXISTS findings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        finding_id TEXT NOT NULL,      -- stable (file, symbol, category) hash
        repo TEXT NOT NULL,
        pr INTEGER NOT NULL,
        review_id INTEGER NOT NULL,
        head_sha TEXT NOT NULL,
        disposition TEXT NOT NULL,
        entry TEXT NOT NULL,           -- LedgerEntry JSON
        comment_id INTEGER,            -- GitHub integer database ID
        node_id TEXT,                  -- GitHub GraphQL node ID
        posted_at REAL,
        addressed_at REAL,
        outcome TEXT,                  -- fixed|wrong|intentional|doesnt_matter
        outcome_source TEXT,
        created REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS findings_pr ON findings(repo, pr)",
    "CREATE INDEX IF NOT EXISTS findings_fid ON findings(repo, finding_id)",
]


@dataclass
class Job:
    id: int
    repo: str
    pr: int
    head_sha: str
    base_sha: str
    installation_id: int | None
    kind: str
    status: str
    attempts: int
    payload: dict[str, Any]


@dataclass
class FindingRow:
    id: int
    finding_id: str
    repo: str
    pr: int
    review_id: int
    head_sha: str
    disposition: str
    entry: LedgerEntry
    comment_id: int | None
    node_id: str | None
    posted_at: float | None
    addressed_at: float | None
    outcome: str | None


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self.ensure(CORE_DDL)

    # --- plumbing ---------------------------------------------------------------

    def ensure(self, ddl: list[str]) -> None:
        with self._lock:
            for stmt in ddl:
                self._conn.execute(stmt)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            nested = self._conn.in_transaction
            self._conn.execute("SAVEPOINT store_tx" if nested else "BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("RELEASE store_tx" if nested else "COMMIT")
            except BaseException:
                if nested:
                    self._conn.execute("ROLLBACK TO store_tx")
                    self._conn.execute("RELEASE store_tx")
                else:
                    self._conn.execute("ROLLBACK")
                raise

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, params)
            return int(cur.lastrowid or 0)

    # --- deliveries ---------------------------------------------------------------

    def seen_delivery(self, delivery_id: str, event: str) -> bool:
        """Record a webhook delivery; return True if it was already seen."""
        with self.tx() as c:
            if c.execute("SELECT 1 FROM deliveries WHERE id=?", (delivery_id,)).fetchone():
                return True
            c.execute("INSERT INTO deliveries VALUES (?,?,?)", (delivery_id, event, time.time()))
            return False

    # --- jobs ------------------------------------------------------------------------

    def enqueue(
        self,
        repo: str,
        pr: int,
        head_sha: str,
        base_sha: str,
        *,
        installation_id: int | None = None,
        kind: str = "review",
        payload: dict[str, Any] | None = None,
    ) -> int:
        """Queue a job and supersede older queued jobs of the same kind for the PR."""
        now = time.time()
        with self.tx() as c:
            if kind == "review":
                same = c.execute(
                    "SELECT id FROM jobs WHERE repo=? AND pr=? AND kind='review' "
                    "AND head_sha=? AND status IN ('queued','running')",
                    (repo, pr, head_sha),
                ).fetchone()
                if same is not None:
                    return int(same[0])
            c.execute(
                "UPDATE jobs SET status='superseded', updated=? "
                "WHERE repo=? AND pr=? AND kind=? AND status='queued'",
                (now, repo, pr, kind),
            )
            cur = c.execute(
                "INSERT INTO jobs (repo, pr, head_sha, base_sha, installation_id, kind, payload, "
                "created, updated) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    repo,
                    pr,
                    head_sha,
                    base_sha,
                    installation_id,
                    kind,
                    json.dumps(payload or {}),
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid or 0)

    def claim(self, kinds: tuple[str, ...] = ("review",)) -> Job | None:
        marks = ",".join("?" for _ in kinds)
        with self.tx() as c:
            row = c.execute(
                f"SELECT * FROM jobs WHERE status='queued' AND kind IN ({marks}) ORDER BY created LIMIT 1",
                kinds,
            ).fetchone()
            if row is None:
                return None
            c.execute(
                "UPDATE jobs SET status='running', attempts=attempts+1, updated=? WHERE id=?",
                (time.time(), row["id"]),
            )
            return _job(row, status="running", attempts=row["attempts"] + 1)

    def finish(self, job_id: int, status: str = "done", error: str | None = None) -> None:
        self.execute(
            "UPDATE jobs SET status=?, error=?, updated=? WHERE id=?",
            (status, error, time.time(), job_id),
        )

    def job(self, job_id: int) -> Job | None:
        rows = self.query("SELECT * FROM jobs WHERE id=?", (job_id,))
        return _job(rows[0]) if rows else None

    # --- reviews ---------------------------------------------------------------------

    def record_review(
        self,
        repo: str,
        pr: int,
        round_: int,
        base_sha: str,
        head_sha: str,
        status: str,
        result_json: str,
        usage: dict[str, Any] | None = None,
        posted: bool = False,
    ) -> int:
        return self.execute(
            "INSERT INTO reviews (repo, pr, round, base_sha, head_sha, status, result, usage, posted, "
            "created) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                repo,
                pr,
                round_,
                base_sha,
                head_sha,
                status,
                result_json,
                json.dumps(usage or {}),
                int(posted),
                time.time(),
            ),
        )

    def reviews_for(self, repo: str, pr: int) -> list[sqlite3.Row]:
        return self.query(
            "SELECT * FROM reviews WHERE repo=? AND pr=? ORDER BY created, id", (repo, pr)
        )

    def record_review_artifacts(self, review_id: int, directory: str) -> None:
        self.ensure(
            [
                "CREATE TABLE IF NOT EXISTS review_artifacts ("
                "review_id INTEGER PRIMARY KEY REFERENCES reviews(id), directory TEXT NOT NULL)"
            ]
        )
        self.execute("INSERT INTO review_artifacts VALUES (?, ?)", (review_id, directory))

    # --- findings ledger ---------------------------------------------------------------

    def record_finding(
        self,
        repo: str,
        pr: int,
        review_id: int,
        entry: LedgerEntry,
        *,
        comment_id: int | None = None,
        node_id: str | None = None,
    ) -> int:
        posted_at = time.time() if comment_id is not None else None
        return self.execute(
            "INSERT INTO findings (finding_id, repo, pr, review_id, head_sha, disposition, entry, "
            "comment_id, node_id, posted_at, created) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                entry.finding_id,
                repo,
                pr,
                review_id,
                entry.head_sha,
                entry.disposition.value,
                entry.model_dump_json(),
                comment_id,
                node_id,
                posted_at,
                time.time(),
            ),
        )

    def findings_for(self, repo: str, pr: int | None = None) -> list[FindingRow]:
        if pr is None:
            rows = self.query("SELECT * FROM findings WHERE repo=? ORDER BY id", (repo,))
        else:
            rows = self.query(
                "SELECT * FROM findings WHERE repo=? AND pr=? ORDER BY id", (repo, pr)
            )
        return [_finding(r) for r in rows]

    def posted_finding_ids(self, repo: str, pr: int) -> frozenset[str]:
        rows = self.query(
            "SELECT DISTINCT finding_id FROM findings WHERE repo=? AND pr=? AND comment_id IS NOT NULL",
            (repo, pr),
        )
        return frozenset(r["finding_id"] for r in rows)

    def finding_by_comment(self, comment_id: int) -> FindingRow | None:
        rows = self.query("SELECT * FROM findings WHERE comment_id=?", (comment_id,))
        return _finding(rows[0]) if rows else None

    def update_finding(self, row_id: int, **fields: Any) -> None:
        allowed = {
            "addressed_at",
            "outcome",
            "outcome_source",
            "comment_id",
            "node_id",
            "posted_at",
            "disposition",
        }
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"cannot update {bad}")
        sets = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE findings SET {sets} WHERE id=?", (*fields.values(), row_id))


def _job(row: sqlite3.Row, **override: Any) -> Job:
    d = dict(row)
    d.update(override)
    return Job(
        id=d["id"],
        repo=d["repo"],
        pr=d["pr"],
        head_sha=d["head_sha"],
        base_sha=d["base_sha"],
        installation_id=d["installation_id"],
        kind=d["kind"],
        status=d["status"],
        attempts=d["attempts"],
        payload=json.loads(d["payload"] or "{}"),
    )


def _finding(row: sqlite3.Row) -> FindingRow:
    return FindingRow(
        id=row["id"],
        finding_id=row["finding_id"],
        repo=row["repo"],
        pr=row["pr"],
        review_id=row["review_id"],
        head_sha=row["head_sha"],
        disposition=row["disposition"],
        entry=LedgerEntry.model_validate_json(row["entry"]),
        comment_id=row["comment_id"],
        node_id=row["node_id"],
        posted_at=row["posted_at"],
        addressed_at=row["addressed_at"],
        outcome=row["outcome"],
    )


_ = Disposition  # re-export convenience for phase modules

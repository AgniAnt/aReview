"""Per-repo comment filter (D4).

Before posting, a new bug is dropped when it is similar (cosine >= threshold)
to at least `min_similar` past findings in the same repo that developers
labelled wrong or doesnt_matter, unless it is similar to at least as many
findings labelled fixed (a tie keeps it). The filter is off until the repo has
`min_labelled` labelled findings (cold start, Q31). Every drop is recorded in
`feedback_filter_drops` with the past findings that caused it, for auditing.

Vectors live in `feedback_vectors`, keyed by findings row; the outcome is read
from `findings` at check time, so relabels take effect without re-embedding.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from areview.feedback import FeedbackConfig
from areview.feedback.embed import Embedder, cosine
from areview.schema.bugs import Bug
from areview.schema.ledger import LedgerEntry, Outcome
from areview.store import Store

DDL = [
    """
    CREATE TABLE IF NOT EXISTS feedback_vectors (
        finding_row INTEGER PRIMARY KEY,   -- findings.id
        repo TEXT NOT NULL,
        embedder TEXT NOT NULL,
        vector TEXT NOT NULL,              -- JSON list of floats (normalised)
        created REAL NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS feedback_vectors_repo ON feedback_vectors(repo, embedder)",
    """
    CREATE TABLE IF NOT EXISTS feedback_filter_drops (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        bug TEXT NOT NULL,                 -- Bug JSON
        rejected TEXT NOT NULL,            -- JSON [{finding_row, outcome, score}]
        fixed TEXT NOT NULL,               -- JSON [{finding_row, outcome, score}]
        created REAL NOT NULL
    )""",
]

REJECTED = frozenset({Outcome.WRONG.value, Outcome.DOESNT_MATTER.value})
INDEXED = REJECTED | {Outcome.FIXED.value}

PrePostFilter = Callable[[str, list[Bug]], list[Bug]]


def bug_text(bug: Bug) -> str:
    return f"{bug.bug_category.value}: {bug.summary}\n{bug.comment}"


@dataclass(frozen=True)
class Match:
    finding_row: int
    outcome: str
    score: float


@dataclass
class Decision:
    bug: Bug
    drop: bool
    reason: str
    rejected: list[Match] = field(default_factory=list)
    fixed: list[Match] = field(default_factory=list)


def labelled_count(store: Store, repo: str) -> int:
    rows = store.query(
        "SELECT COUNT(*) AS n FROM findings WHERE repo=? AND comment_id IS NOT NULL "
        "AND outcome IS NOT NULL",
        (repo,),
    )
    return int(rows[0]["n"])


def index_repo(store: Store, embedder: Embedder, repo: str) -> int:
    """Embed labelled findings (fixed / wrong / doesnt_matter) not yet indexed. Returns count."""
    store.ensure(DDL)
    marks = ",".join("?" for _ in INDEXED)
    rows = store.query(
        "SELECT f.id, f.entry FROM findings f LEFT JOIN feedback_vectors v "
        "ON v.finding_row = f.id AND v.embedder = ? "
        f"WHERE f.repo=? AND f.comment_id IS NOT NULL AND f.outcome IN ({marks}) "
        "AND v.finding_row IS NULL ORDER BY f.id",
        (embedder.name, repo, *sorted(INDEXED)),
    )
    if not rows:
        return 0

    texts = [bug_text(LedgerEntry.model_validate_json(r["entry"]).bug) for r in rows]
    vectors = embedder.embed(texts)
    now = time.time()
    with store.tx() as c:
        for r, vec in zip(rows, vectors, strict=True):
            c.execute(
                "INSERT OR REPLACE INTO feedback_vectors VALUES (?,?,?,?,?)",
                (int(r["id"]), repo, embedder.name, json.dumps(vec), now),
            )
    return len(rows)


class CommentFilter:
    def __init__(self, store: Store, embedder: Embedder, cfg: FeedbackConfig | None = None) -> None:
        self.store = store
        self.embedder = embedder
        self.cfg = cfg or FeedbackConfig()
        store.ensure(DDL)

    def __call__(self, repo: str, bugs: list[Bug]) -> list[Bug]:
        """The pre-post filter: return the bugs to keep, recording each drop."""
        decisions = self.evaluate(repo, bugs)
        for d in decisions:
            if d.drop:
                self._record(repo, d)
        return [d.bug for d in decisions if not d.drop]

    def evaluate(self, repo: str, bugs: list[Bug]) -> list[Decision]:
        """Decide without recording (used by `filter-check` dry runs)."""
        if not bugs:
            return []
        if not self.cfg.filter_enabled:
            return [Decision(b, False, "filter disabled") for b in bugs]
        n = labelled_count(self.store, repo)
        if n < self.cfg.min_labelled:
            return [
                Decision(b, False, f"cold start: {n}/{self.cfg.min_labelled} labelled")
                for b in bugs
            ]
        index_repo(self.store, self.embedder, repo)
        past = self._past(repo)
        vectors = self.embedder.embed([bug_text(b) for b in bugs])
        return [self.decide(b, v, past) for b, v in zip(bugs, vectors, strict=True)]

    def decide(
        self, bug: Bug, vec: list[float], past: list[tuple[int, str, list[float]]]
    ) -> Decision:
        """The similarity rule alone: `past` holds (finding row, outcome, vector)."""
        rejected: list[Match] = []
        fixed: list[Match] = []
        for row, outcome, pv in past:
            score = cosine(vec, pv)
            if score < self.cfg.filter_threshold:
                continue
            m = Match(row, outcome, round(score, 4))
            (rejected if outcome in REJECTED else fixed).append(m)
        if len(rejected) < self.cfg.filter_min_similar:
            reason = f"similar to {len(rejected)} rejected (< {self.cfg.filter_min_similar})"
            return Decision(bug, False, reason, rejected, fixed)
        if len(fixed) >= len(rejected):
            reason = f"similar to {len(rejected)} rejected but {len(fixed)} fixed"
            return Decision(bug, False, reason, rejected, fixed)
        reason = f"similar to {len(rejected)} rejected, {len(fixed)} fixed"
        return Decision(bug, True, reason, rejected, fixed)

    def _past(self, repo: str) -> list[tuple[int, str, list[float]]]:
        marks = ",".join("?" for _ in INDEXED)
        rows = self.store.query(
            "SELECT v.finding_row, f.outcome, v.vector FROM feedback_vectors v "
            "JOIN findings f ON f.id = v.finding_row "
            f"WHERE v.repo=? AND v.embedder=? AND f.outcome IN ({marks}) ORDER BY v.finding_row",
            (repo, self.embedder.name, *sorted(INDEXED)),
        )
        return [(int(r["finding_row"]), str(r["outcome"]), json.loads(r["vector"])) for r in rows]

    def _record(self, repo: str, d: Decision) -> None:
        self.store.execute(
            "INSERT INTO feedback_filter_drops (repo, bug, rejected, fixed, created) "
            "VALUES (?,?,?,?,?)",
            (
                repo,
                d.bug.model_dump_json(),
                json.dumps([m.__dict__ for m in d.rejected]),
                json.dumps([m.__dict__ for m in d.fixed]),
                time.time(),
            ),
        )


def make_filter(
    store: Store, embedder: Embedder, cfg: FeedbackConfig | None = None
) -> CommentFilter:
    """Build the pre-post filter Phase 4's Poster accepts: `(repo, bugs) -> bugs`."""
    return CommentFilter(store, embedder, cfg)


def drops_for(store: Store, repo: str) -> list[dict[str, object]]:
    store.ensure(DDL)
    rows = store.query("SELECT * FROM feedback_filter_drops WHERE repo=? ORDER BY id", (repo,))
    return [
        {
            "id": r["id"],
            "bug": json.loads(r["bug"]),
            "rejected": json.loads(r["rejected"]),
            "fixed": json.loads(r["fixed"]),
            "created": r["created"],
        }
        for r in rows
    ]

"""Audit trail (spec §7.2): every score, its inputs, reasons, band, and decision."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from areview.store import Store

if TYPE_CHECKING:
    from areview.risk.bands import RiskAssessment
    from areview.risk.gate import GateDecision

DDL = [
    """
    CREATE TABLE IF NOT EXISTS risk_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repo TEXT NOT NULL,
        pr INTEGER,
        base_sha TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        created REAL NOT NULL,
        weights_version TEXT NOT NULL,
        score REAL NOT NULL,
        band TEXT NOT NULL,
        hard_blocks TEXT NOT NULL,      -- JSON [{area, reasons}]
        factors TEXT NOT NULL,          -- JSON [{name, score, weight, reasons}]
        inputs TEXT NOT NULL,           -- JSON facts, evidence, breaker
        required INTEGER,               -- NULL when only scored (no gate)
        present INTEGER,
        approvers TEXT NOT NULL DEFAULT '[]',
        decision TEXT NOT NULL,         -- check conclusion, or 'scored'
        advisory INTEGER,
        check_run_id INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS risk_audit_pr ON risk_audit(repo, pr, created)",
]


def record(
    store: Store,
    repo: str,
    pr: int | None,
    a: RiskAssessment,
    d: GateDecision | None = None,
) -> int:
    store.ensure(DDL)
    full = a.to_dict()
    inputs = {
        "inputs": full["inputs"],
        "notes": full["notes"],
        "breaker": full["breaker"],
        "weights": full["weights"],
        "effort": full["effort"],
        "ignored_reviews": d.ignored if d else [],
    }
    return store.execute(
        """INSERT INTO risk_audit (repo, pr, base_sha, head_sha, created, weights_version,
            score, band, hard_blocks, factors, inputs, required, present, approvers, decision,
            advisory, check_run_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            repo,
            pr,
            a.base,
            a.head,
            time.time(),
            a.weights_version,
            a.score,
            a.band.value,
            json.dumps(full["hard_blocks"]),
            json.dumps(full["factors"]),
            json.dumps(inputs),
            d.required if d else None,
            d.present if d else None,
            json.dumps(d.approvers if d else []),
            d.conclusion if d else "scored",
            int(d.advisory) if d else None,
            d.check_run_id if d else None,
        ),
    )


def rows_for(store: Store, repo: str, pr: int | None = None) -> list[dict[str, Any]]:
    store.ensure(DDL)
    sql = "SELECT * FROM risk_audit WHERE repo = ?"
    params: list[str | int] = [repo]
    if pr is not None:
        sql += " AND pr = ?"
        params.append(pr)
    out = []
    for r in store.query(sql + " ORDER BY created, id", tuple(params)):
        row = dict(r)
        for k in ("hard_blocks", "factors", "inputs", "approvers"):
            row[k] = json.loads(row[k])
        out.append(row)
    return out


def latest_gate(store: Store, repo: str, pr: int, head: str) -> dict[str, Any] | None:
    store.ensure(DDL)
    rows = store.query(
        "SELECT check_run_id, inputs FROM risk_audit WHERE repo=? AND pr=? AND head_sha=? "
        "AND check_run_id IS NOT NULL ORDER BY id DESC LIMIT 1",
        (repo, pr, head),
    )
    if not rows:
        return None
    row = dict(rows[0])
    row["inputs"] = json.loads(row["inputs"])
    return row

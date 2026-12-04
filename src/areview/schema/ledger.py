"""Findings ledger records (spec D9, D11; plan §2.4).

Severity, confidence, and verifier verdicts live here, never in `bugs` (§4.2).
Phase 3 writes the ledger to a local JSON file per run; Phase 4 moves it into
Postgres and fills in the GitHub comment IDs.
"""

from __future__ import annotations

import hashlib
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from areview.schema.bugs import Bug


class Verdict(StrEnum):
    CONFIRMED = "confirmed"
    REFUTED = "refuted"
    UNCERTAIN = "uncertain"
    DETERMINISTIC = "deterministic"  # proven by the binding checker; no LLM verifier needed


class Disposition(StrEnum):
    POSTED = "posted"
    HELD = "held"  # unconfirmed or missing evidence (D3)
    DROPPED_NIT = "dropped_nit"  # style / naming / cleanup (D4)
    DROPPED_DUPLICATE = "dropped_duplicate"
    DROPPED_CAP = "dropped_cap"
    DROPPED_INVALID = "dropped_invalid"
    DROPPED_OUTSIDE_DIFF = "dropped_outside_diff"


class Outcome(StrEnum):
    """Author-response labels (D9). Filled in by the Phase 5 feedback loop."""

    FIXED = "fixed"
    WRONG = "wrong"
    INTENTIONAL = "intentional"
    DOESNT_MATTER = "doesnt_matter"


class LedgerEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    finding_id: str
    head_sha: str
    source: str  # "impact" | "analyze" | "profile:<name>" | "tester" | "dependencies"
    bug: Bug
    verdict: Verdict
    verdict_reason: str = ""
    evidence: str = ""
    disposition: Disposition
    symbol: str = ""
    github_comment_id: int | None = None  # integer database ID (G21)
    github_node_id: str | None = None  # GraphQL node ID (G21)
    outcome: Outcome | None = None


def finding_id(changed_file: str, symbol: str, category: str) -> str:
    """Stable ID from (file, symbol, category) so re-runs can suppress re-posts (D11)."""
    raw = f"{changed_file}\0{symbol}\0{category}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]

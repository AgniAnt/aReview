"""Bands, required approvals, and review depth (spec §7.2, D2, D7).

Score band: Low < medium_at <= Medium < high_at <= High (defaults 24 and 65,
so 24 is Medium). Then the circuit breaker may tighten one level, and a hard
block forces at least Medium. Approvals: Low 0, Medium 1, High 2.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum

from areview.impact.git import Repo
from areview.risk import RiskConfig
from areview.risk.breaker import BreakerDecision
from areview.risk.factors import Factor, VerificationEvidence, gather, score_factors, total
from areview.risk.hardblocks import HardBlock, detect


class Band(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


ORDER = (Band.LOW, Band.MEDIUM, Band.HIGH)
APPROVALS = {Band.LOW: 0, Band.MEDIUM: 1, Band.HIGH: 2}


def band_for(score: float, cfg: RiskConfig) -> Band:
    if score >= cfg.high_at:
        return Band.HIGH
    if score >= cfg.medium_at:
        return Band.MEDIUM
    return Band.LOW


def tighten(band: Band) -> Band:
    return ORDER[min(ORDER.index(band) + 1, len(ORDER) - 1)]


def classify(
    score: float,
    hard_blocks: list[HardBlock],
    cfg: RiskConfig,
    breaker: BreakerDecision | None = None,
) -> tuple[Band, list[str]]:
    band = band_for(score, cfg)
    notes = [f"score {score:g} -> {band.value}"]
    if breaker is not None and breaker.tripped:
        band = tighten(band)
        notes.append(f"circuit breaker tripped ({breaker.reason}) -> {band.value}")
    if hard_blocks and band is Band.LOW:
        band = Band.MEDIUM
        notes.append("hard block -> at least medium")
    return band, notes


def effort_for(band: Band, hard_blocked: bool) -> str:
    """Analyze/verify effort for the review agent (D7)."""
    return "max" if band is Band.HIGH or hard_blocked else "high"


@dataclass
class RiskAssessment:
    base: str
    head: str
    score: float
    band: Band
    factors: list[Factor]
    hard_blocks: list[HardBlock]
    weights_version: str
    weights: dict[str, float]
    notes: list[str]
    inputs: dict[str, object] = field(default_factory=dict)
    breaker: BreakerDecision | None = None

    @property
    def hard_blocked(self) -> bool:
        return bool(self.hard_blocks)

    @property
    def band_approvals(self) -> int:
        return APPROVALS[self.band]

    @property
    def effort(self) -> str:
        return effort_for(self.band, self.hard_blocked)

    def to_dict(self) -> dict[str, object]:
        return {
            "base": self.base,
            "head": self.head,
            "score": self.score,
            "band": self.band.value,
            "band_approvals": self.band_approvals,
            "effort": self.effort,
            "weights_version": self.weights_version,
            "weights": self.weights,
            "factors": [{**f.to_dict(), "weight": self.weights[f.name]} for f in self.factors],
            "hard_blocks": [h.to_dict() for h in self.hard_blocks],
            "notes": self.notes,
            "breaker": self.breaker.to_dict() if self.breaker else None,
            "inputs": self.inputs,
        }


def assess(
    repo: Repo,
    base: str,
    head: str,
    cfg: RiskConfig,
    evidence: VerificationEvidence | None = None,
    breaker: BreakerDecision | None = None,
) -> RiskAssessment:
    facts, report = gather(repo, base, head, cfg)
    factors = score_factors(facts, cfg, evidence)
    score = total(factors, cfg)
    blocks = detect(facts.paths, facts.symbols, report.graph, cfg)
    band, notes = classify(score, blocks, cfg, breaker)
    return RiskAssessment(
        base=report.base,
        head=report.head,
        score=score,
        band=band,
        factors=factors,
        hard_blocks=blocks,
        weights_version=cfg.weights_version,
        weights=dict(cfg.weights),
        notes=notes,
        inputs={
            **facts.to_dict(),
            "evidence": evidence.to_dict() if evidence else None,
        },
        breaker=breaker,
    )

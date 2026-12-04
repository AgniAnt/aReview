"""Approval gating as a check run (spec §7.2, D2).

Publishes `areview/risk` on the PR head with the band, score, reasons, hard
blocks, and required vs present human approvals. Enforcement comes from branch
protection requiring this check; the bot never submits an approval.

Counted approvals: distinct human reviewers whose latest decisive review is
APPROVED on the current head SHA. Bots, our own app, and the PR author never
count; approvals on older commits are stale (approvals reset on new commits).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from areview.github.client import GitHub
from areview.risk import RiskConfig, audit
from areview.risk.bands import Band, RiskAssessment
from areview.store import Store

DECISIVE = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")


class StaleAssessment(RuntimeError):
    """The assessment was computed for a different commit than the PR head."""


@dataclass
class Approvals:
    approvers: list[str] = field(default_factory=list)
    ignored: list[str] = field(default_factory=list)  # "login: why"


def count_approvals(
    reviews: list[dict[str, Any]], head_sha: str, author: str, cfg: RiskConfig
) -> Approvals:
    own = {a.lower() for a in cfg.app_logins}
    ordered = sorted(enumerate(reviews), key=lambda iv: (iv[1].get("submitted_at") or "", iv[0]))
    latest: dict[str, tuple[str, dict[str, Any]]] = {}
    out = Approvals()
    skipped: set[str] = set()
    for _, r in ordered:
        user = r.get("user") or {}
        login = str(user.get("login") or "")
        state = str(r.get("state") or "").upper()
        if state not in DECISIVE or not login:
            continue
        why = None
        if login.lower() in own:
            why = "our own app"
        elif user.get("type") == "Bot" or login.lower().endswith("[bot]"):
            why = "bot"
        elif login.lower() == author.lower():
            why = "PR author"
        if why:
            if state == "APPROVED" and login not in skipped:
                skipped.add(login)
                out.ignored.append(f"{login}: {why}")
            continue
        latest[login.lower()] = login, r
    for _, (login, r) in sorted(latest.items()):
        state = str(r["state"]).upper()
        if state != "APPROVED":
            out.ignored.append(f"{login}: latest review is {state.lower()}")
        elif r.get("commit_id") != head_sha:
            out.ignored.append(f"{login}: approved {str(r.get('commit_id'))[:12]}, not head")
        else:
            out.approvers.append(login)
    return out


def required_approvals(a: RiskAssessment, cfg: RiskConfig) -> int:
    """Band approvals, except Low needs one human unless auto_approve_low is on."""
    if a.band is Band.LOW and not a.hard_blocked and not cfg.auto_approve_low:
        return 1
    return a.band_approvals


@dataclass
class GateDecision:
    repo: str
    pr: int
    head_sha: str
    band: Band
    score: float
    required: int
    present: int
    approvers: list[str]
    ignored: list[str]
    satisfied: bool
    conclusion: str
    advisory: bool
    title: str
    summary: str
    check_run_id: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {**self.__dict__, "band": self.band.value}


def decide(
    a: RiskAssessment, approvals: Approvals, repo: str, pr: int, cfg: RiskConfig
) -> GateDecision:
    required = required_approvals(a, cfg)
    present = len(approvals.approvers)
    satisfied = present >= required
    if cfg.advisory:
        conclusion = "neutral"
    else:
        conclusion = "success" if satisfied else cfg.insufficient_conclusion
    title = (
        f"{'[advisory] ' if cfg.advisory else ''}Risk {a.band.value} ({a.score:g}): "
        f"{present}/{required} human approvals" + (" - hard block" if a.hard_blocked else "")
    )
    return GateDecision(
        repo=repo,
        pr=pr,
        head_sha=a.head,
        band=a.band,
        score=a.score,
        required=required,
        present=present,
        approvers=approvals.approvers,
        ignored=approvals.ignored,
        satisfied=satisfied,
        conclusion=conclusion,
        advisory=cfg.advisory,
        title=title,
        summary=render_summary(a, approvals, required, cfg),
    )


def render_summary(a: RiskAssessment, approvals: Approvals, required: int, cfg: RiskConfig) -> str:
    lines = [
        f"**Band:** {a.band.value}  **Score:** {a.score:g}/100  "
        f"**Review effort:** {a.effort}  **Weights:** {a.weights_version}",
        "",
        f"**Approvals:** {len(approvals.approvers)} of {required} required on `{a.head[:12]}`"
        + (f" ({', '.join(approvals.approvers)})" if approvals.approvers else ""),
    ]
    if a.band is Band.LOW and required == 0:
        lines.append("Low band with auto-approval enabled: no human approval required.")
    if approvals.ignored:
        lines.append("Not counted: " + "; ".join(approvals.ignored))
    if cfg.advisory:
        lines.append("_Advisory mode: this check does not block merging._")
    lines += ["", "| Factor | Score | Weight | Why |", "|---|---|---|---|"]
    for f in a.factors:
        why = "; ".join(f.reasons).replace("|", "\\|")
        lines.append(f"| {f.name} | {f.score:g} | {a.weights[f.name]:g} | {why} |")
    if a.hard_blocks:
        lines += ["", "**Hard blocks** (always need a human):"]
        for h in a.hard_blocks:
            lines.append(f"- {h.area}: " + "; ".join(h.reasons[:5]))
    lines += ["", "Band: " + "; ".join(a.notes)]
    return "\n".join(lines)


def run_gate(
    gh: GitHub,
    repo: str,
    pr: int,
    assessment: RiskAssessment,
    cfg: RiskConfig,
    store: Store | None = None,
) -> GateDecision:
    """Count approvals, publish the check run, and record the audit row. Never approves."""
    pull = gh.get_pull(repo, pr)
    head = str(pull["head"]["sha"])
    if assessment.head != head:
        raise StaleAssessment(f"assessment is for {assessment.head[:12]}, PR head is {head[:12]}")
    author = str((pull.get("user") or {}).get("login") or "")
    approvals = count_approvals(gh.list_reviews(repo, pr), head, author, cfg)
    d = decide(assessment, approvals, repo, pr, cfg)
    previous = audit.latest_gate(store, repo, pr, head) if store is not None else None
    if previous is None:
        d.check_run_id = gh.create_check_run(
            repo, head, cfg.check_name, d.conclusion, d.title, d.summary
        )
    else:
        check_id = int(previous["check_run_id"])
        gh.update_check_run(repo, check_id, d.conclusion, d.title, d.summary)
        d.check_run_id = check_id
    if store is not None:
        audit.record(store, repo, pr, assessment, d)
    return d

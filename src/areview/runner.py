"""How the worker runs a review: in-process (dev/tests) or in a sandbox (production).

The worker holds GitHub credentials; the runner never receives them (D5, D6).
It gets a read-only checkout, the two SHAs, and options, and returns the
ReviewRun the pipeline produced.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from areview.agent.review import ExternalFinding, ReviewOptions, ReviewRun, review
from areview.impact.git import Repo
from areview.llm.base import LLM


@dataclass(frozen=True)
class RunRequest:
    checkout: Path  # local git checkout containing both SHAs
    base: str
    head: str
    mode: str = "agent"  # "agent" | "deterministic"
    pr_description: str = ""
    trusted_base: str | None = None  # PR target-branch commit; see ReviewOptions
    prior_posted: frozenset[str] = frozenset()
    max_findings: int = 10
    analyze_effort: str | None = None
    profiles: tuple[str, ...] = ()
    select_flows: bool = False
    extra: dict[str, Any] = field(default_factory=dict)  # phase-specific (tester results, ...)
    external_findings: tuple[ExternalFinding, ...] = ()
    wiki_snapshot: Path | None = None
    linked_tickets: str | None = None


class ReviewRunner(Protocol):
    def run(self, req: RunRequest) -> ReviewRun: ...


class InProcessRunner:
    """Runs the pipeline in this process. For development and tests only: it shares
    the worker's environment, so it gives no isolation."""

    def __init__(self, make_llm: Any = None, options_hook: Any = None) -> None:
        self.make_llm = make_llm  # () -> LLM, required for agent mode
        self.options_hook = options_hook  # (RunRequest, ReviewOptions) -> ReviewOptions

    def run(self, req: RunRequest) -> ReviewRun:
        opts = ReviewOptions(
            mode=req.mode,
            pr_description=req.pr_description,
            trusted_base=req.trusted_base,
            prior_posted=req.prior_posted,
            max_findings=req.max_findings,
            analyze_effort=req.analyze_effort,
            profiles=req.profiles,
            select_flows=req.select_flows,
            external_findings=list(req.external_findings),
        )
        if self.options_hook is not None:
            opts = self.options_hook(req, opts)
        llm: LLM | None = self.make_llm() if req.mode == "agent" and self.make_llm else None
        return review(Repo(req.checkout), req.base, req.head, opts, llm)

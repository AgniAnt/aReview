"""Run flows after the review, so what analysis observed can select them.

The default order runs the tester first, from changed paths only, and hands its
findings to the review. This order reviews first, then runs the path-selected flows
plus the ones matched by observed behaviour or asked for by the model-assisted
selector, and applies Submit's rules to the combined findings. Flows only ever come
from the target branch's flow map; nothing here can add one or change its steps.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Protocol

from areview.agent.flow_select import observations
from areview.agent.review import ExternalFinding, ReviewRun, attach_external
from areview.impact.diff import parse_diff
from areview.impact.git import Repo
from areview.schema.result import Complete, Incomplete, IncompleteReason


class Tested(Protocol):
    @property
    def findings(self) -> Sequence[ExternalFinding]: ...
    @property
    def incomplete(self) -> str | None: ...


def verify_after_review[T: Tested](
    run: ReviewRun,
    repo: Repo,
    base: str,
    head: str,
    test: Callable[[list[str], list[str]], T],  # (observed, picked) -> tester report
    *,
    prior_posted: frozenset[str] = frozenset(),
    max_findings: int = 10,
) -> tuple[ReviewRun, T]:
    """Test what the review observed and fold the evidence back into it. Flows run even
    when the review is incomplete (path selection does not depend on it), but such a
    review stays incomplete, and an unfinished tester makes a complete one so (D13)."""
    tested = test(observations(run.ledger), [c.name for c in run.flow_selection])
    if tested.incomplete:
        if isinstance(run.result, Complete):
            failure = Incomplete(IncompleteReason.BRANCH_FAILED, tested.incomplete)
            run = replace(run, result=failure)
        return run, tested
    if not tested.findings:
        return run, tested
    base_sha, head_sha = repo.resolve(base), repo.resolve(head)
    changed = {f.path for f in parse_diff(repo.diff(base_sha, head_sha)) if f.path}
    run = attach_external(
        run,
        tested.findings,
        changed=changed,
        head=head_sha,
        prior_posted=prior_posted,
        max_findings=max_findings,
    )
    return run, tested

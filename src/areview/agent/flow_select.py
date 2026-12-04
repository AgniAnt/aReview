"""Model-assisted selection of verification flows (spec §2.5, D6, D10; plan §8, G2).

After Analyze and Verify, a cheap model may ask for approved flows to run in addition
to the ones the changed paths select. The model is given no tools. Its only possible
output is a list of names from a closed set: flows the target branch marked
`model_selectable`, each a fixed sign-in, checkout, or other functional script with
reviewed steps. It cannot write or alter a step, name a command or an address, or
reach a credential, and it cannot remove a flow that the changed paths selected.

The flow scripts run later, in the offline tester container, never in this process.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from areview.context.untrusted import UNTRUSTED_PREAMBLE, wrap
from areview.impact.git import Repo
from areview.llm.base import LLM, StageConfig, Tier, ToolSpec, strict_object
from areview.schema.flows import FlowChoice
from areview.schema.ledger import Disposition, LedgerEntry, Verdict
from areview.tester.config import FlowConfig, FlowSpec, load_flow_config

SELECT = StageConfig("select_flows", Tier.CHEAP, effort="low", max_turns=3)
MAX_SKILL_CHARS = 4_000
MAX_PATHS = 200
MAX_OBSERVATIONS = 20
MAX_REASON_CHARS = 300
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")

PROMPT = f"""You choose which approved verification flows should also run for a pull request.

A flow is a fixed script that maintainers reviewed and merged on the target branch. It \
walks one user journey against a disposable local copy of the app and asserts the result. \
You cannot change or write a flow, run commands, open addresses, or see credentials. Your \
only action is to call submit_flow_selection with names from the approved list.

Flows whose path globs match the changed files run anyway. Add another approved flow when \
the observed behaviour or the changed files give a concrete reason that its journey could \
now behave differently, for example a changed helper that sign-in or checkout depends on. \
Leave it out otherwise. An empty list is a valid answer.

Call submit_flow_selection once.

{UNTRUSTED_PREAMBLE}"""


@dataclass(frozen=True)
class ApprovedFlow:
    spec: FlowSpec
    steps: str  # the reviewed SKILL.md from the target branch


def approved(repo: Repo, trusted_base: str) -> list[ApprovedFlow]:
    """Flows the target branch approved for model selection, with their reviewed steps."""
    config: FlowConfig | None = load_flow_config(repo, trusted_base)
    if config is None:
        return []
    out = []
    sha = repo.resolve(trusted_base)
    for spec in config.functional_only().flow:
        if not spec.model_selectable:
            continue
        steps = repo.show(sha, spec.skill)
        if steps is None:
            raise ValueError(f"flow {spec.name!r}: reviewed steps {spec.skill!r} are not on base")
        out.append(ApprovedFlow(spec, steps[:MAX_SKILL_CHARS]))
    return out


def observations(entries: Sequence[LedgerEntry]) -> list[str]:
    """What Analyze and change impact observed, one line each. Refuted claims and nits
    are left out; unconfirmed ones are exactly what a flow can settle."""
    out = []
    for entry in entries:
        if entry.source == "dependencies" or entry.verdict is Verdict.REFUTED:
            continue
        if entry.disposition in (Disposition.DROPPED_NIT, Disposition.DROPPED_INVALID):
            continue
        bug = entry.bug
        line = f"{bug.changed_file}:{bug.changed_lines} {bug.bug_category.value}: {bug.summary}"
        out.append(one_line(line))
    return list(dict.fromkeys(out))[:MAX_OBSERVATIONS]


def one_line(text: str, limit: int = MAX_REASON_CHARS) -> str:
    return _CONTROL.sub(" ", text).strip()[:limit]


def select(
    llm: LLM,
    flows: Sequence[ApprovedFlow],
    changed_paths: Sequence[str],
    observed: Sequence[str],
) -> list[FlowChoice]:
    """Ask the model which approved flows to add. Names outside the list are discarded."""
    if not flows:
        return []
    names = [f.spec.name for f in flows]
    terminal = ToolSpec(
        "submit_flow_selection",
        "Submit the approved flows to run in addition to the path-selected ones.",
        strict_object(
            {
                "flows": {
                    "type": "array",
                    "items": strict_object(
                        {
                            "name": {"type": "string", "enum": names},
                            "reason": {"type": "string"},
                        }
                    ),
                }
            }
        ),
    )
    catalogue = "\n\n".join(
        wrap(
            f"approved flow {f.spec.name}",
            f"name: {f.spec.name}\ncategory: {f.spec.bug_category.value}\n"
            f"verifies: {f.spec.description}\npaths: {', '.join(f.spec.paths)}\n\n{f.steps}",
        )
        for f in flows
    )
    paths = [one_line(p) for p in changed_paths[:MAX_PATHS]]
    brief = "\n\n".join(
        [
            "Approved flows (from the target branch):\n" + catalogue,
            "Changed files:\n" + wrap("changed_files", "\n".join(paths) or "(none)"),
            "Observed by analysis (unconfirmed unless proven by a flow):\n"
            + wrap("observations", "\n".join(observed) or "(nothing)"),
        ]
    )
    out = llm.run_tool_loop(SELECT, PROMPT, brief, [], terminal)
    return _choices(out.get("flows"), set(names))


def _choices(raw: Any, allowed: set[str]) -> list[FlowChoice]:
    # A selection that is not a list is a failed branch, not an empty selection (D13).
    if not isinstance(raw, list):
        raise ValueError("flow selection was not a list")
    chosen: dict[str, FlowChoice] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if isinstance(name, str) and name in allowed and name not in chosen:
            chosen[name] = FlowChoice(name, one_line(str(item.get("reason") or "")))
    return list(chosen.values())

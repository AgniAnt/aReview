"""New dependency names in lockfiles (plan §8: flag them as `security` candidates).

A name that appears in a lockfile at head but not at base is recorded in the ledger as
a held `security` candidate and shown to the analyst. It is never posted on its own:
adding a dependency is not a bug, so a finding still needs analysis, evidence, and an
independent verifier. This reads files; it installs and fetches nothing.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import PurePosixPath

from areview.impact.git import Repo
from areview.schema.bugs import Bug, BugCategory
from areview.schema.ledger import Disposition, LedgerEntry, Verdict, finding_id

MAX_NEW = 50
_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:[<>=!~@;#]|$)")


@dataclass(frozen=True)
class NewDependency:
    file: str
    name: str
    line: int


class UnreadableLockfile(ValueError):
    pass


def _is_lockfile(path: str) -> bool:
    name = PurePosixPath(path).name
    return name in {"uv.lock", "poetry.lock", "package-lock.json", "npm-shrinkwrap.json"} or (
        name.startswith("requirements") and name.endswith(".txt")
    )


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked_names(path: str, text: str) -> set[str]:
    """Package names a lockfile pins. Raises UnreadableLockfile."""
    name = PurePosixPath(path).name
    try:
        if name in {"uv.lock", "poetry.lock"}:
            return {_canonical(str(p["name"])) for p in tomllib.loads(text).get("package", [])}
        if name.endswith(".json"):
            data = json.loads(text)
            found = {
                str(key).rsplit("node_modules/", 1)[1]
                for key in data.get("packages", {})
                if "node_modules/" in str(key)
            }
            pending = [data.get("dependencies", {})]  # lockfileVersion 1 nests these
            while pending:
                for dep, info in pending.pop().items():
                    found.add(str(dep))
                    pending.append(info.get("dependencies", {}) if isinstance(info, dict) else {})
            return found
        return {
            _canonical(m.group(1)) for line in text.splitlines() if (m := _REQUIREMENT.match(line))
        }
    except (
        tomllib.TOMLDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        AttributeError,
    ) as e:
        raise UnreadableLockfile(f"{path}: {type(e).__name__}") from e


def _line_of(text: str, name: str) -> int:
    pattern = re.compile(re.escape(name).replace(r"\-", "[-_.]"), re.IGNORECASE)
    return next((n for n, line in enumerate(text.splitlines(), 1) if pattern.search(line)), 1)


def new_dependencies(repo: Repo, base: str, head: str, changed: list[str]) -> list[NewDependency]:
    found: list[NewDependency] = []
    for path in sorted(p for p in changed if _is_lockfile(p)):
        after = repo.show(head, path)
        if after is None:
            continue
        before = repo.show(base, path)
        try:
            added = locked_names(path, after) - (locked_names(path, before) if before else set())
        except UnreadableLockfile:
            continue
        found += [NewDependency(path, name, _line_of(after, name)) for name in sorted(added)]
    return found[:MAX_NEW]


def ledger_entry(head: str, dep: NewDependency) -> LedgerEntry:
    bug = Bug(
        changed_file=dep.file,
        changed_lines=str(dep.line),
        bug_category=BugCategory.SECURITY,
        summary="New dependency name in a lockfile",
        comment=f"`{dep.name.replace('`', '')[:200]}` is locked at head and not at base.",
        diff_fix_suggestion="```diff\n```",
    )
    return LedgerEntry(
        finding_id=finding_id(dep.file, dep.name, BugCategory.SECURITY.value),
        head_sha=head,
        source="dependencies",
        bug=bug,
        verdict=Verdict.UNCERTAIN,
        verdict_reason="new dependency name: a candidate to check, not a finding",
        disposition=Disposition.HELD,
        symbol=dep.name,
    )

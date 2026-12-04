"""Harvest reverted changes from git history as eval records (plan §4.1, G17).

A revert is evidence that a change was bad, but not always that it had a bug:
changes also get reverted for timing, CI flakes, or design disagreements. So
every harvested record is unaudited and unlabelled. A person reads the revert
reason, fills `known_bugs`, and sets `audited` before the record counts.

To make labelling fast, each record carries in `meta`:
- the revert commit and its message (often states what broke),
- linked issue/PR numbers,
- a `bug_signal` score from keywords like "regression" or "breaks",
- `candidate_locations`: the changed non-test Python hunks at head, with the
  enclosing symbol, so labelling is mostly picking from a list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from areview.evaluation.dataset import DatasetRecord
from areview.impact.diff import parse_diff
from areview.impact.git import GitError, Repo
from areview.impact.pyast import collect_definitions, innermost, parse
from areview.schema.bugs import format_line_range

# `Revert "Title"`, `Revert "Title (#12)" (#34)`, Django's `Refs #1 -- Reverted "Fixed #2 -- ..."`,
# and gitmoji prefixes like `⏪️ Revert "..."`.
REVERT_SUBJECT = re.compile(
    r'^[^\w"]*'
    r"(?:(?:Refs|Fixed|Fixes|Fix)\s+#\d+(?:,\s*#\d+)*\s+--\s+)?"
    r'Revert(?:ed)?\s+"(?P<title>.+)"(?:\s*\(#(?P<pr>\d+)\))?\.?\s*$'
)
REVERTS_SHA = re.compile(r"reverts?\s+commit\s+(?P<sha>[0-9a-f]{7,40})", re.IGNORECASE)
REVERTS_PR = re.compile(r"\bReverts\s+[\w.-]+/[\w.-]+#(?P<pr>\d+)")
TRAILING_PR = re.compile(r"\(#(?P<pr>\d+)\)\s*$")
ISSUE_REF = re.compile(r"(?:#|issues/|pull/|ticket[- ]?#?)(?P<n>\d{1,7})", re.IGNORECASE)

BUG_WORDS = re.compile(
    r"\b(bug|regress\w*|break\w*|broke|crash\w*|fail\w*|error|exception|incorrect|wrong|"
    r"traceback|typeerror|attributeerror|keyerror|valueerror|importerror|hang\w*|leak\w*|"
    r"corrupt\w*|security|cve)\b",
    re.IGNORECASE,
)
NON_BUG_WORDS = re.compile(
    r"\b(accident\w*|by mistake|wrong branch|premature\w*|not ready|release|"
    r"discussion|reconsider|design|changelog|typo|docs?|version bump)\b",
    re.IGNORECASE,
)
TEST_PATH = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)conftest\.py$")
DOC_PATH = re.compile(r"(^|/)(docs?|examples?)/")


@dataclass(frozen=True)
class _Commit:
    sha: str
    subject: str
    body: str
    when: int


@dataclass
class HarvestStats:
    repo: str
    revert_commits: int = 0
    unresolved: int = 0
    revert_of_revert: int = 0
    no_python: int = 0
    too_large: int = 0
    kept: int = 0

    def row(self) -> str:
        return (
            f"{self.repo:<28} reverts={self.revert_commits:<4} kept={self.kept:<4} "
            f"no_py={self.no_python:<4} too_large={self.too_large:<3} "
            f"revert_of_revert={self.revert_of_revert:<3} unresolved={self.unresolved}"
        )


def _log(repo: Repo, max_commits: int) -> list[_Commit]:
    raw = repo.git("log", f"-n{max_commits}", "--format=%H%x00%s%x00%b%x00%ct%x1e", "HEAD")
    out: list[_Commit] = []
    for entry in raw.split("\x1e"):
        entry = entry.strip("\n")
        if not entry.strip():
            continue
        parts = (entry.split("\x00") + ["", "", "0"])[:4]
        out.append(_Commit(parts[0].strip(), parts[1], parts[2], int(parts[3] or 0)))
    return out


def _find_reverted(
    repo: Repo, c: _Commit, by_subject: dict[str, str], by_pr: dict[str, str]
) -> str | None:
    m = REVERTS_SHA.search(c.body)
    if m:
        try:
            return repo.resolve(m.group("sha"))
        except GitError:
            pass
    sm = REVERT_SUBJECT.match(c.subject)
    if sm:
        title = sm.group("title").strip()
        if title in by_subject:
            return by_subject[title]
        tp = TRAILING_PR.search(title)
        if tp and tp.group("pr") in by_pr:
            return by_pr[tp.group("pr")]
    pm = REVERTS_PR.search(c.body)
    if pm and pm.group("pr") in by_pr:
        return by_pr[pm.group("pr")]
    return None


def _is_source(path: str) -> bool:
    return path.endswith(".py") and not TEST_PATH.search(path) and not DOC_PATH.search(path)


def _candidate_locations(repo: Repo, base: str, head: str) -> tuple[list[dict[str, Any]], int, int]:
    files = parse_diff(repo.diff(base, head))
    locations: list[dict[str, Any]] = []
    py_files = 0
    lines_changed = 0
    for fc in files:
        lines_changed += len(fc.head_lines) + len(fc.base_lines)
        if not fc.path or not _is_source(fc.path):
            continue
        py_files += 1
        src = repo.show(head, fc.path)
        defs = []
        if src is not None:
            try:
                defs = collect_definitions(parse(src, fc.path), fc.path)
            except SyntaxError:
                defs = []
        # Group contiguous changed head lines into ranges, tagged with the enclosing symbol.
        for start, end in _ranges(sorted(fc.head_lines)):
            d = innermost(defs, start)
            locations.append(
                {
                    "changed_file": fc.path,
                    "changed_lines": format_line_range(start, end),
                    "symbol": d.full_name if d else "",
                }
            )
    return locations, py_files, lines_changed


def _ranges(lines: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for n in lines:
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def harvest_reverts(
    repo_path: Path,
    *,
    limit: int = 200,
    max_commits: int = 50_000,
    max_lines: int = 1500,
    origin: str | None = None,
) -> tuple[list[DatasetRecord], HarvestStats]:
    repo = Repo(repo_path)
    name = repo_path.name
    stats = HarvestStats(name)
    commits = _log(repo, max_commits)
    by_subject: dict[str, str] = {}
    by_pr: dict[str, str] = {}
    for c in commits:
        by_subject.setdefault(c.subject.strip(), c.sha)
        tp = TRAILING_PR.search(c.subject)
        if tp and not REVERT_SUBJECT.match(c.subject):
            by_pr.setdefault(tp.group("pr"), c.sha)
    when = {c.sha: c.when for c in commits}
    if origin is None:
        origin = repo.git("config", "--get", "remote.origin.url", check=False).strip() or None

    records: list[DatasetRecord] = []
    seen: set[str] = set()
    for c in commits:
        sm = REVERT_SUBJECT.match(c.subject)
        if sm is None and not (
            c.subject.lower().startswith("revert") and REVERTS_SHA.search(c.body)
        ):
            continue
        stats.revert_commits += 1
        title = sm.group("title") if sm else c.subject
        if REVERT_SUBJECT.match(title) or title.startswith(("Revert", "Reapply")):
            stats.revert_of_revert += 1  # a re-land; the original "bug" is the revert itself
            continue
        reverted = _find_reverted(repo, c, by_subject, by_pr)
        if reverted is None or reverted in seen:
            stats.unresolved += reverted is None
            continue
        seen.add(reverted)
        try:
            base = repo.resolve(f"{reverted}^")
        except GitError:
            stats.unresolved += 1
            continue
        locations, py_files, lines_changed = _candidate_locations(repo, base, reverted)
        if py_files == 0:
            stats.no_python += 1
            continue
        if lines_changed > max_lines:
            stats.too_large += 1
            continue

        text = f"{c.subject}\n{c.body}"
        bug_hits = sorted({m.group(0).lower() for m in BUG_WORDS.finditer(text)})
        non_bug_hits = sorted({m.group(0).lower() for m in NON_BUG_WORDS.finditer(text)})
        reverted_subject = next((x.subject for x in commits if x.sha == reverted), "")
        days = None
        if reverted in when and when[reverted] and c.when:
            days = round((c.when - when[reverted]) / 86400, 1)
        records.append(
            DatasetRecord(
                pr_id=f"{name}/revert/{reverted[:12]}",
                repo=str(repo_path.resolve()),
                base_ref=base,
                head_ref=reverted,
                known_bugs=[],
                split="train",
                source="revert",
                reason=f"Reverted by {c.sha[:12]}: {c.subject}",
                audited=False,
                notes="Pick the buggy location(s) from meta.candidate_locations, set "
                "bug_category, then set audited=true. Leave known_bugs empty and set "
                "meta.not_a_bug=true if the revert was not for a defect.",
                meta={
                    "origin": origin,
                    "reverted_subject": reverted_subject,
                    "revert_sha": c.sha,
                    "revert_message": text.strip()[:2000],
                    "days_to_revert": days,
                    "refs": sorted({m.group("n") for m in ISSUE_REF.finditer(text)}),
                    "bug_signal": len(bug_hits) - len(non_bug_hits),
                    "bug_words": bug_hits,
                    "non_bug_words": non_bug_hits,
                    "python_files": py_files,
                    "lines_changed": lines_changed,
                    "candidate_locations": locations[:40],
                    "harvested_at": datetime.now(UTC).date().isoformat(),
                },
            )
        )
        stats.kept += 1
        if len(records) >= limit:
            break
    records.sort(key=lambda r: (-int(r.meta["bug_signal"]), r.meta["lines_changed"]))
    return records, stats

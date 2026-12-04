"""Harvest bug-introducing changes from fix commits (SZZ; plan §4.1).

Young, fast-moving repos rarely revert; they fix forward. SZZ (Śliwerski,
Zimmermann, Zeller, 2005) recovers the change that introduced a bug:

1. Find fix commits (message says fix/bug/regression/crash, touches source).
2. Blame the lines each fix deletes or changes, at the fix's parent.
3. The commits those lines come from are bug-introducing candidates, and the
   blamed lines are the bug's location in that commit.

SZZ is noisy: fixes also touch lines that were never buggy (refactors, style),
and some "fixes" are features. So records are unaudited, and the blamed lines
are only `szz_locations` hints that a labeller confirms or rejects.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from areview.evaluation.dataset import DatasetRecord
from areview.evaluation.harvest import ISSUE_REF, _candidate_locations, _is_source, _ranges
from areview.impact.diff import parse_diff
from areview.impact.git import GitError, Repo
from areview.schema.bugs import format_line_range

FIX_SUBJECT = re.compile(
    r"\b(fix(e[sd])?|bug|regression|crash(es|ed)?|broken|hotfix|patch(ed)?)\b", re.IGNORECASE
)
NOT_FIX = re.compile(
    r"\b(typo|docs?|readme|changelog|lint|format(ting)?|style|ci|test(s)?|bump|release|"
    r"version|merge|revert|refactor|rename|chore)\b",
    re.IGNORECASE,
)
TRIVIAL_LINE = re.compile(r"^\s*(#.*|\"\"\"|'''|[)\]}],?|pass|else:|try:|finally:)?\s*$")


@dataclass
class SzzStats:
    repo: str
    fix_commits: int = 0
    blamed_lines: int = 0
    introducing: int = 0
    too_old: int = 0
    too_large: int = 0
    kept: int = 0

    def row(self) -> str:
        return (
            f"{self.repo:<28} fixes={self.fix_commits:<5} blamed_lines={self.blamed_lines:<6} "
            f"introducing={self.introducing:<5} too_old={self.too_old:<4} "
            f"too_large={self.too_large:<4} kept={self.kept}"
        )


@dataclass
class _Intro:
    sha: str
    lines: dict[str, set[int]] = field(default_factory=lambda: defaultdict(set))
    fixes: list[tuple[str, str]] = field(default_factory=list)  # (sha, subject)


CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(\([^)]*\))?!?:\s")


def _is_fix(subject: str) -> bool:
    m = CONVENTIONAL.match(subject)
    if m:  # a conventional-commit type is authoritative: "feat: ... regression check" is not a fix
        return m.group("type") in ("fix", "hotfix", "bugfix")
    return bool(FIX_SUBJECT.search(subject)) and not NOT_FIX.search(subject.split(":")[0])


def _blame(repo: Repo, rev: str, path: str, lines: list[int]) -> list[tuple[str, str, int, str]]:
    """Return (commit, original path, original line, text) per line, via porcelain blame."""
    args = ["blame", "--porcelain", "-w", rev]
    for a, b in _ranges(lines):
        args += ["-L", f"{a},{b}"]
    args += ["--", path]
    try:
        out = repo.git(*args)
    except GitError:
        return []
    result: list[tuple[str, str, int, str]] = []
    filenames: dict[str, str] = {}
    sha = ""
    orig = 0
    for line in out.splitlines():
        if line.startswith("\t"):
            result.append((sha, filenames.get(sha, path), orig, line[1:]))
            continue
        parts = line.split(" ")
        if len(parts) >= 3 and len(parts[0]) == 40 and parts[1].isdigit():
            sha, orig = parts[0], int(parts[1])
        elif parts[0] == "filename":
            filenames[sha] = line[len("filename ") :]
    return result


def harvest_fixes(
    repo_path: Path,
    *,
    limit: int = 200,
    max_commits: int = 5000,
    max_lines: int = 800,
    max_age_days: float = 365.0,
) -> tuple[list[DatasetRecord], SzzStats]:
    repo = Repo(repo_path)
    name = repo_path.name
    stats = SzzStats(name)
    log = repo.git("log", f"-n{max_commits}", "--no-merges", "--format=%H%x00%s%x00%ct%x1e", "HEAD")
    when: dict[str, int] = {}
    subjects: dict[str, str] = {}
    fixes: list[str] = []
    for entry in log.split("\x1e"):
        parts = entry.strip("\n").split("\x00")
        if len(parts) < 3 or not parts[0].strip():
            continue
        sha, subject, ts = parts[0].strip(), parts[1], int(parts[2] or 0)
        when[sha], subjects[sha] = ts, subject
        if _is_fix(subject):
            fixes.append(sha)

    intros: dict[str, _Intro] = {}
    for fix in fixes:
        try:
            parent = repo.resolve(f"{fix}^")
        except GitError:
            continue
        files = [
            f
            for f in parse_diff(repo.diff(parent, fix))
            if f.old_path and f.path and _is_source(f.path)
        ]
        if not files:
            continue
        stats.fix_commits += 1
        for fc in files:
            if not fc.removed_lines:
                continue
            for sha, orig_path, orig_line, text in _blame(
                repo, parent, fc.old_path, sorted(fc.removed_lines)
            ):
                if TRIVIAL_LINE.match(text) or sha.startswith("^") or sha == "0" * 40:
                    continue
                stats.blamed_lines += 1
                intro = intros.setdefault(sha, _Intro(sha))
                intro.lines[orig_path].add(orig_line)
                if (fix, subjects[fix]) not in intro.fixes:
                    intro.fixes.append((fix, subjects[fix]))

    stats.introducing = len(intros)
    # More distinct fixes pointing at one commit is stronger evidence; ties go to more blamed lines.
    ranked = sorted(
        intros.values(), key=lambda i: (-len(i.fixes), -sum(len(v) for v in i.lines.values()))
    )
    candidates: list[DatasetRecord] = []
    for intro in ranked:
        fix_times = [when.get(f, 0) for f, _ in intro.fixes]
        intro_time = when.get(intro.sha)
        if intro_time is None:
            try:
                intro_time = int(repo.git("log", "-1", "--format=%ct", intro.sha).strip() or 0)
            except GitError:
                continue
        days = (min(fix_times) - intro_time) / 86400 if fix_times and intro_time else None
        if days is not None and days > max_age_days:
            stats.too_old += 1
            continue
        try:
            base = repo.resolve(f"{intro.sha}^")
        except GitError:
            continue
        locations, py_files, lines_changed = _candidate_locations(repo, base, intro.sha)
        if py_files == 0:
            continue
        if lines_changed > max_lines:
            stats.too_large += 1
            continue
        szz_locations = [
            {"changed_file": path, "changed_lines": format_line_range(a, b)}
            for path, lines in sorted(intro.lines.items())
            for a, b in _ranges(sorted(lines))
        ]
        intro_subject = (
            subjects.get(intro.sha) or repo.git("log", "-1", "--format=%s", intro.sha).strip()
        )
        fix_text = "\n".join(s for _, s in intro.fixes)
        candidates.append(
            DatasetRecord(
                pr_id=f"{name}/szz/{intro.sha[:12]}",
                repo=str(repo_path.resolve()),
                base_ref=base,
                head_ref=intro.sha,
                known_bugs=[],
                split="train",
                source="fix",
                reason=f"Lines later changed by fix {intro.fixes[0][0][:12]}: {intro.fixes[0][1]}",
                audited=False,
                notes="SZZ candidate: confirm the blamed lines were actually buggy (not just "
                "refactored), pick bug_category, then set audited=true.",
                meta={
                    "origin": repo.git("config", "--get", "remote.origin.url", check=False).strip()
                    or None,
                    "introducing_subject": intro_subject,
                    "fixes": [{"sha": f, "subject": s} for f, s in intro.fixes[:5]],
                    "days_to_fix": round(days, 1) if days is not None else None,
                    "refs": sorted({m.group("n") for m in ISSUE_REF.finditer(fix_text)}),
                    "szz_locations": szz_locations[:20],
                    "python_files": py_files,
                    "lines_changed": lines_changed,
                    "candidate_locations": locations[:40],
                    "harvested_at": datetime.now(UTC).date().isoformat(),
                },
            )
        )
        if len(candidates) >= limit * 3:
            break

    # Prefer small, focused changes: blamed lines as a share of the change size.
    def density(r: DatasetRecord) -> float:
        blamed = sum(
            int(loc["changed_lines"].split("-")[-1]) - int(loc["changed_lines"].split("-")[0]) + 1
            for loc in r.meta["szz_locations"]
        )
        return blamed / max(int(r.meta["lines_changed"]), 1)

    records = sorted(candidates, key=lambda r: -density(r))[:limit]
    stats.kept = len(records)
    return records, stats

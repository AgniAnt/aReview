"""Replay risk scoring over history (plan §10 exit criteria).

Two groups of real commits per repository are assessed exactly as the gate would:
- `reverted`: commits a later `git revert` undid (harvest records, source "revert");
- `control`: a deterministic sample of other non-merge commits from the same date
  range and size limits, excluding reverts.

The report gives the band distribution of each group (for code owners to review), how
well the score separates them, every hard-block path the gate missed, and
sensitive-looking paths that no area covers.

Limits: a control commit may still have been buggy and fixed forward; a revert is not
always a defect; no test evidence is available historically, so the verification-gap
factor is the same for every commit.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import statistics
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from areview.evaluation.dataset import DatasetRecord
from areview.impact.git import GitError, Repo
from areview.risk import RiskConfig
from areview.risk.bands import Band, assess
from areview.risk.hardblocks import glob_match

GROUPS = ("reverted", "control")
CODE_AND_CONFIG = (".py", ".yml", ".yaml", ".toml", ".sql", ".json")
MAX_CHANGED_LINES = 1500  # the harvester's limit, applied to both groups
MIN_FOR_SEPARATION = 20  # fewer commits per group than this says nothing
SENSITIVE = re.compile(
    r"(?i)(auth|login|passw|session|token|secret|credential|payment|billing|checkout|migrat"
    r"|permission|csrf|crypt|signing)"
)


@dataclass(frozen=True)
class Commit:
    repo: str  # local path
    base: str
    head: str
    group: str


@dataclass
class Scored:
    repo: str
    head: str
    group: str
    score: float | None = None
    band: str = ""
    hard_areas: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)  # "area: path" the gate did not block
    uncovered: list[str] = field(default_factory=list)  # sensitive-looking, in no area
    seconds: float = 0.0
    error: str = ""


def changed_paths(repo: Repo, base: str, head: str) -> list[str]:
    """Both sides of every change, straight from git: independent of the risk pipeline."""
    out = repo.git("diff", "--name-only", "--no-renames", "-z", base, head, "--")
    return sorted(p for p in out.split("\0") if p)


def score_commit(commit: Commit, cfg: RiskConfig) -> Scored:
    result = Scored(Path(commit.repo).name, commit.head, commit.group)
    started = time.monotonic()
    try:
        repo = Repo(Path(commit.repo))
        assessment = assess(repo, commit.base, commit.head, cfg)
        paths = changed_paths(repo, commit.base, commit.head)
    except Exception as e:  # noqa: BLE001 - a commit that cannot be scored is reported
        result.error = f"{type(e).__name__}: {str(e)[:300]}"
        result.seconds = round(time.monotonic() - started, 3)
        return result
    result.seconds = round(time.monotonic() - started, 3)
    result.score, result.band = assessment.score, assessment.band.value
    result.hard_areas = sorted(h.area for h in assessment.hard_blocks)
    for path in paths:
        areas = [a for a, globs in cfg.block_globs.items() if glob_match(path, globs)]
        result.missed += [f"{a}: {path}" for a in areas if a not in result.hard_areas]
        if (
            not areas
            and path.endswith(CODE_AND_CONFIG)
            and SENSITIVE.search(path)
            and not glob_match(path, cfg.test_globs)
        ):
            result.uncovered.append(path)
    return result


def reverted_commits(records: Iterable[DatasetRecord], repo: Path) -> list[Commit]:
    """The reverted changes harvested from `repo`."""
    found = []
    for r in records:
        if r.source == "revert" and Path(r.repo).name == repo.name:
            found.append(Commit(str(repo), r.base_ref, r.head_ref, "reverted"))
    return found


def control_commits(repo: Path, reverted: Sequence[Commit], count: int) -> list[Commit]:
    """`count` ordinary commits from the reverted commits' date range, in an order fixed
    by their hashes so the sample is reproducible."""
    if not reverted or count <= 0:
        return []
    git = Repo(repo)
    stamps = [int(git.git("show", "-s", "--format=%ct", c.head).strip()) for c in reverted]
    log = git.git(
        "log",
        "--no-merges",
        "--format=%x00%H %P%x01%ct%x01%s",
        "--numstat",
        f"--since=@{min(stamps)}",
        f"--until=@{max(stamps)}",
        "HEAD",
    )
    excluded = {c.head for c in reverted}
    eligible: list[tuple[str, str]] = []
    for chunk in log.split("\0")[1:]:
        header, _, stats = chunk.partition("\n")
        ids, _, rest = header.partition("\x01")
        _, _, subject = rest.partition("\x01")
        shas = ids.split()
        if len(shas) != 2 or shas[0] in excluded or "revert" in subject.lower():
            continue
        rows = [line.split("\t") for line in stats.splitlines() if line.count("\t") == 2]
        lines = sum(int(a) + int(d) for a, d, _ in rows if a.isdigit() and d.isdigit())
        if lines <= MAX_CHANGED_LINES and any(path.endswith(".py") for _, _, path in rows):
            eligible.append((shas[0], shas[1]))
    eligible.sort(key=lambda pair: hashlib.sha256(pair[0].encode()).hexdigest())
    return [Commit(str(repo), parent, head, "control") for head, parent in eligible[:count]]


def auc(positive: Sequence[float], negative: Sequence[float]) -> float | None:
    """Probability that a random reverted commit outscores a random control (ties half)."""
    if not positive or not negative:
        return None
    wins = sum((p > n) + 0.5 * (p == n) for p in positive for n in negative)
    return wins / (len(positive) * len(negative))


def _auc_interval(
    positive: Sequence[float], negative: Sequence[float], iters: int = 1000
) -> tuple[float, float] | None:
    if len(positive) < 2 or len(negative) < 2:
        return None
    rng = random.Random(7)
    values = sorted(
        auc(rng.choices(positive, k=len(positive)), rng.choices(negative, k=len(negative))) or 0.0
        for _ in range(iters)
    )
    return round(values[int(0.025 * iters)], 3), round(values[int(0.975 * iters) - 1], 3)


def _quantile(values: Sequence[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def summarise(rows: Sequence[Scored], cfg: RiskConfig) -> dict[str, Any]:
    scored = [r for r in rows if not r.error]
    groups: dict[str, Any] = {}
    for group in GROUPS:
        mine = [r for r in scored if r.group == group]
        scores = [r.score for r in mine if r.score is not None]
        bands = Counter(r.band for r in mine)
        groups[group] = {
            "commits": len(mine),
            "bands": {b.value: bands.get(b.value, 0) for b in Band},
            "hard_blocked": sum(bool(r.hard_areas) for r in mine),
            "areas": dict(sorted(Counter(a for r in mine for a in r.hard_areas).items())),
            "score_mean": round(statistics.fmean(scores), 2) if scores else None,
            "score_median": round(statistics.median(scores), 2) if scores else None,
        }
    positive = [r.score for r in scored if r.group == "reverted" and r.score is not None]
    negative = [r.score for r in scored if r.group == "control" and r.score is not None]
    enough = min(len(positive), len(negative)) >= MIN_FOR_SEPARATION
    separation = auc(positive, negative)
    repos: dict[str, Any] = {}
    for name in sorted({r.repo for r in rows}):
        mine = [r for r in rows if r.repo == name]
        seconds = [r.seconds for r in mine if not r.error]
        repos[name] = {
            "reverted": sum(r.group == "reverted" and not r.error for r in mine),
            "control": sum(r.group == "control" and not r.error for r in mine),
            "errors": sum(bool(r.error) for r in mine),
            "seconds_median": _quantile(seconds, 0.5),
            "seconds_max": max(seconds, default=None),
        }
    seconds = [r.seconds for r in scored]
    uncovered = Counter(f"{r.repo}:{p}" for r in scored for p in r.uncovered)
    return {
        "weights_version": cfg.weights_version,
        "thresholds": {"medium_at": cfg.medium_at, "high_at": cfg.high_at},
        "commits": len(rows),
        "errors": [asdict(r) for r in rows if r.error],
        "groups": groups,
        "separation": {
            "auc": None if separation is None else round(separation, 3),
            "ci95": _auc_interval(positive, negative),
            "enough_data": enough,
        },
        "hard_block_misses": [f"{r.repo} {r.head[:12]} {m}" for r in scored for m in r.missed],
        "uncovered_sensitive_paths": {
            "commits": sum(bool(r.uncovered) for r in scored),
            "paths": [p for p, _ in uncovered.most_common()],
        },
        "assess_seconds": {
            "median": _quantile(seconds, 0.5),
            "p95": _quantile(seconds, 0.95),
            "max": max(seconds, default=None),
        },
        "repos": repos,
    }


def markdown(summary: dict[str, Any]) -> str:
    sep = summary["separation"]
    lines = [
        "# Historical risk replay",
        "",
        f"Weights `{summary['weights_version']}`, medium at {summary['thresholds']['medium_at']:g}, "
        f"high at {summary['thresholds']['high_at']:g}. {summary['commits']} commits, "
        f"{len(summary['errors'])} could not be scored.",
        "",
        "| group | commits | low | medium | high | hard-blocked | median score |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, g in summary["groups"].items():
        b = g["bands"]
        lines.append(
            f"| {name} | {g['commits']} | {b['low']} | {b['medium']} | {b['high']} "
            f"| {g['hard_blocked']} | {g['score_median']} |"
        )
    note = "" if sep["enough_data"] else " (too few commits to conclude anything)"
    seconds = summary["assess_seconds"]
    lines += [
        "",
        f"Separation (AUC, reverted over control): {sep['auc']}, 95% interval {sep['ci95']}{note}.",
        f"Hard-block paths missed: {len(summary['hard_block_misses'])}.",
        f"Seconds per assessment: median {seconds['median']}, p95 {seconds['p95']}, "
        f"max {seconds['max']}.",
        "",
        "## Hard-block areas",
        "",
        "| area | reverted | control |",
        "|---|---|---|",
    ]
    areas = sorted({a for g in summary["groups"].values() for a in g["areas"]})
    lines += [
        f"| {a} | {summary['groups']['reverted']['areas'].get(a, 0)} "
        f"| {summary['groups']['control']['areas'].get(a, 0)} |"
        for a in areas
    ]
    lines += [
        "",
        "## Per repository",
        "",
        "| repo | reverted | control | errors | median s | max s |",
        "|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {name} | {r['reverted']} | {r['control']} | {r['errors']} | {r['seconds_median']} "
        f"| {r['seconds_max']} |"
        for name, r in summary["repos"].items()
    ]
    uncovered = summary["uncovered_sensitive_paths"]
    lines += [
        "",
        "## Sensitive-looking paths outside every area (for code owners)",
        "",
        f"{len(uncovered['paths'])} paths in {uncovered['commits']} commits. First 40:",
        "",
    ]
    lines += [f"- `{p}`" for p in uncovered["paths"][:40]]
    return "\n".join(lines) + "\n"


def replay(
    records: Sequence[DatasetRecord],
    repos: Sequence[Path],
    cfg: RiskConfig,
    *,
    controls_per_revert: float = 1.0,
    limit: int | None = None,
    jobs: int = 1,
) -> tuple[list[Scored], dict[str, Any]]:
    commits: list[Commit] = []
    skipped: list[str] = []
    for repo in repos:
        reverted = reverted_commits(records, repo.resolve())
        if limit is not None:
            reverted = reverted[:limit]
        if not reverted:
            skipped.append(repo.name)
            continue
        try:
            controls = control_commits(
                repo.resolve(), reverted, round(len(reverted) * controls_per_revert)
            )
        except GitError as e:
            raise ValueError(f"{repo}: {e}") from e
        commits += [*reverted, *controls]
    if not commits:
        raise ValueError("no revert records match the given repositories")
    if jobs > 1:
        with ProcessPoolExecutor(max_workers=jobs) as pool:
            rows = list(pool.map(score_commit, commits, [cfg] * len(commits)))
    else:
        rows = [score_commit(c, cfg) for c in commits]
    summary = summarise(rows, cfg)
    summary["repositories_without_revert_records"] = skipped
    summary["heads"] = {r.name: Repo(r.resolve()).resolve("HEAD") for r in repos}
    return rows, summary


def write(out: Path, rows: Sequence[Scored], summary: dict[str, Any]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "commits.jsonl").write_text("".join(json.dumps(asdict(r)) + "\n" for r in rows))
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    (out / "history.md").write_text(markdown(summary))

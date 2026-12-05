"""Turn deterministic impact candidates into `bugs` entries (spec §3.3, §4, D3)."""

from __future__ import annotations

from areview.impact.git import Repo
from areview.impact.pipeline import ImpactCandidate, ImpactReport
from areview.schema.bugs import Bug, BugCategory, format_line_range

MAX_CALLERS_LISTED = 5


def candidate_to_bug(repo: Repo, report: ImpactReport, cand: ImpactCandidate) -> Bug:
    sym = cand.symbol
    calls = cand.failing_calls
    listed = ", ".join(
        f"`{fc.site.file}:{fc.site.line}` in `{fc.site.caller}` ({fc.reason})"
        for fc in calls[:MAX_CALLERS_LISTED]
    )
    more = f" and {len(calls) - MAX_CALLERS_LISTED} more" if len(calls) > MAX_CALLERS_LISTED else ""
    outside = any(not fc.site.in_diff for fc in calls)
    where = " (outside the diff context)" if outside else ""
    name = sym.qualname.rsplit(".", 1)[-1]

    if cand.category is BugCategory.CONTRACT_MISMATCH and cand.contract:
        cc = cand.contract
        summary = f"Signature of '{sym.qualname}' changed without updating its callers."
        comment = (
            f"'{sym.qualname}' changed from `{cc.base.render(name)}` to `{cc.head.render(name)}` "
            f"({'; '.join(cc.reasons)}). These call sites{where} no longer bind to the new "
            f"signature: {listed}{more}. Reproduction: calling it as at the first site raises "
            f"TypeError."
        )
        line = cand.anchor_line
        fix = _signature_fix(repo, report.head, cand.anchor_file, line, cc.reasons)
        lines = format_line_range(line, line)
        file = cand.anchor_file
    else:
        summary = f"'{sym.qualname}' was removed but is still called."
        comment = (
            f"'{sym.qualname}' no longer exists at head, but these call sites{where} still call "
            f"it: {listed}{more}. Reproduction: importing or calling it at the first site raises "
            f"ImportError, AttributeError, or NameError."
        )
        first = calls[0].site
        if first.in_diff or first.file in report.changed_paths():
            file, line = first.file, first.line
        else:
            file, line = cand.anchor_file, sym.changed_lines[0]
        lines = format_line_range(line, line)
        fix = _caller_fix(repo, report.head, first.file, first.line, sym.qualname)
    return Bug(
        changed_file=file,
        changed_lines=lines,
        bug_category=cand.category,
        summary=summary,
        comment=comment,
        diff_fix_suggestion=fix,
    )


def _line(repo: Repo, sha: str, path: str, line: int) -> str:
    src = repo.show(sha, path) or ""
    lines = src.splitlines()
    return lines[line - 1] if 0 < line <= len(lines) else ""


def _signature_fix(repo: Repo, sha: str, path: str, line: int, reasons: tuple[str, ...]) -> str:
    current = _line(repo, sha, path, line)
    added = [r.split("'")[1] for r in reasons if r.endswith("added without a default")]
    if added and current.rstrip().endswith("):"):
        fixed = current
        for name in added:
            fixed = fixed.replace(f"{name})", f"{name}=None)").replace(f"{name},", f"{name}=None,")
        if fixed != current:
            return f"```diff\n-{current}\n+{fixed}\n```"
    return (
        f"```diff\n {current}\n"
        f"+    # Restore backward compatibility (e.g. give new parameters defaults), or update "
        f"every caller listed above.\n```"
    )


def _caller_fix(repo: Repo, sha: str, path: str, line: int, qualname: str) -> str:
    current = _line(repo, sha, path, line)
    return (
        f"```diff\n-{current}\n"
        f"+{current}  # TODO: '{qualname}' was removed; call its replacement here\n```"
    )

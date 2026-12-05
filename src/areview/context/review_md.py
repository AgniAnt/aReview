"""Project `review.md` loading (spec §2.3, D10).

Format: ordinary Markdown. A level-2 section whose heading carries a paths
comment applies only when a changed file matches one of its globs:

    ## Payments gotchas <!-- paths: payments/**, billing/*.py -->

Sections without a paths comment always load.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

from areview.impact.git import Repo

CANDIDATE_NAMES = ("review.md", "REVIEW.md", ".github/review.md", "docs/review.md")
_PATHS = re.compile(r"<!--\s*paths:\s*(?P<globs>[^>]*?)\s*-->")


@dataclass(frozen=True)
class Section:
    heading: str
    body: str
    globs: tuple[str, ...]

    def applies(self, changed: list[str]) -> bool:
        if not self.globs:
            return True
        return any(_match(path, g) for path in changed for g in self.globs)


def _match(path: str, glob: str) -> bool:
    if fnmatch.fnmatch(path, glob):
        return True
    # Treat "dir/**" as "anything under dir/".
    return glob.endswith("/**") and path.startswith(glob[:-2])


def parse(text: str) -> tuple[str, list[Section]]:
    preamble: list[str] = []
    sections: list[Section] = []
    heading: str | None = None
    globs: tuple[str, ...] = ()
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if heading is not None:
                sections.append(Section(heading, "\n".join(body).strip(), globs))
            m = _PATHS.search(line)
            globs = tuple(g.strip() for g in m.group("globs").split(",") if g.strip()) if m else ()
            heading = _PATHS.sub("", line[3:]).strip()
            body = []
        elif heading is None:
            preamble.append(line)
        else:
            body.append(line)
    if heading is not None:
        sections.append(Section(heading, "\n".join(body).strip(), globs))
    return "\n".join(preamble).strip(), sections


def load(repo: Repo, sha: str, changed: list[str]) -> str:
    """Return the applicable `review.md` text at `sha`, or "" if there is none.

    Read from base, not head, so a PR cannot rewrite the rules it is reviewed by.
    """
    for name in CANDIDATE_NAMES:
        text = repo.show(sha, name)
        if text is None:
            continue
        preamble, sections = parse(text)
        parts = [preamble] if preamble else []
        parts += [f"## {s.heading}\n{s.body}" for s in sections if s.applies(changed)]
        return "\n\n".join(parts).strip()
    return ""

"""Read-only tools the agent queries for context (spec §2.4 rev 2, P16).

Context is fetched on demand through these tools rather than pre-stuffed.
Everything is read at the head commit. Repository text is returned wrapped as
untrusted (D5). No tool writes anything.
"""

from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass, field
from typing import Any

from areview.context.untrusted import wrap
from areview.impact.binding import check_binding
from areview.impact.callgraph import Lookup, lookup_missing_method
from areview.impact.contracts import signature_of
from areview.impact.git import Repo
from areview.impact.pipeline import ImpactReport
from areview.impact.pyast import FuncNode
from areview.llm.base import ToolSpec, strict_object

MAX_READ_LINES = 400
MAX_GREP_RESULTS = 60
MAX_LIST = 300


@dataclass
class RepoTools:
    repo: Repo
    report: ImpactReport
    files_read: set[str] = field(default_factory=set)
    extra: list[ToolSpec] = field(default_factory=list)  # phase extensions (wiki, tickets)

    @property
    def head(self) -> str:
        return self.report.head

    # --- handlers -----------------------------------------------------------

    def read_file(self, args: dict[str, Any]) -> str:
        path = str(args["path"])
        src = self.repo.show(self.head, path)
        if src is None:
            return f"error: '{path}' does not exist at head"
        lines = src.splitlines()
        start = max(int(args.get("start_line") or 1), 1)
        end = int(args.get("end_line") or len(lines))
        end = min(end, len(lines), start + MAX_READ_LINES - 1)
        self.files_read.add(path)
        body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
        note = f"(lines {start}-{end} of {len(lines)})"
        return wrap(f"{path}:{start}-{end}", f"{note}\n{body}")

    def grep(self, args: dict[str, Any]) -> str:
        pattern = str(args["pattern"])
        try:
            re.compile(pattern)
        except re.error as e:
            return f"error: invalid regex: {e}"
        glob = args.get("path_glob") or None
        hits = self.repo.grep(self.head, pattern, glob)
        more = f"\n... {len(hits) - MAX_GREP_RESULTS} more" if len(hits) > MAX_GREP_RESULTS else ""
        if not hits:
            return "no matches"
        return wrap(f"grep {pattern}", "\n".join(hits[:MAX_GREP_RESULTS]) + more)

    def list_files(self, args: dict[str, Any]) -> str:
        glob = str(args.get("glob") or "*")
        files = [f for f in self.repo.ls_files(self.head) if fnmatch.fnmatch(f, glob)]
        more = f"\n... {len(files) - MAX_LIST} more" if len(files) > MAX_LIST else ""
        if not files:
            return "no files"
        return wrap(f"files {glob}", "\n".join(files[:MAX_LIST]) + more)

    def find_callers(self, args: dict[str, Any]) -> str:
        name = str(args["symbol"])
        graph = self.report.graph
        sites = graph.callers_of(name)
        if not sites and name not in graph.definitions:
            near = [d for d in graph.definitions if d.endswith("." + name) or d == name]
            hint = f" Did you mean: {', '.join(near[:10])}?" if near else ""
            return wrap("callers", f"no definition or call sites for '{name}'.{hint}")
        rows = [cs.to_dict() for cs in sites[:MAX_GREP_RESULTS]]
        body = {
            "symbol": name,
            "callers": rows,
            "total": len(sites),
            "in_degree": graph.in_degree(name),
        }
        return wrap("callers", json.dumps(body))

    def check_binding_tool(self, args: dict[str, Any]) -> str:
        """The checker's verdict. Names in it come from the repository, so it is wrapped."""
        callee, file, line = str(args["callee"]), str(args["file"]), int(args["line"])
        return wrap("binding check", json.dumps(self._binding(callee, file, line)))

    def _binding(self, callee: str, file: str, line: int) -> dict[str, str]:
        graph = self.report.graph
        site = next(
            (cs for cs in graph.callers_of(callee) if cs.file == file and cs.line == line), None
        )
        if site is None:
            return {"status": "unknown", "reason": f"no resolved call to {callee} at {file}:{line}"}
        d = graph.definitions.get(callee)
        if d is None:
            status, d = lookup_missing_method(graph, callee)
            if status is Lookup.UNKNOWN:
                return {"status": "unknown", "reason": f"'{callee}' may come from elsewhere"}
            if d is None:
                return {"status": "fails", "reason": f"'{callee}' does not exist at head"}
        if not isinstance(d.node, FuncNode):
            return {"status": "unknown", "reason": "callee is not a function"}
        res = check_binding(signature_of(d.node), site.args, site.implicit_first, d.decorators)
        return {"status": res.status.value, "reason": res.reason}

    # --- specs ---------------------------------------------------------------

    def specs(self, *, binding: bool = True) -> list[ToolSpec]:
        nullable_int = {"type": ["integer", "null"]}
        specs = [
            ToolSpec(
                "read_file",
                "Read a file at the PR head commit, with line numbers. Use start_line/end_line "
                f"for large files (max {MAX_READ_LINES} lines per call).",
                strict_object(
                    {
                        "path": {"type": "string", "description": "Repo-relative path"},
                        "start_line": nullable_int,
                        "end_line": nullable_int,
                    }
                ),
                self.read_file,
            ),
            ToolSpec(
                "grep",
                "Search the repository at head with an extended regex (git grep -E). "
                "Returns path:line:text.",
                strict_object(
                    {
                        "pattern": {"type": "string"},
                        "path_glob": {
                            "type": ["string", "null"],
                            "description": "Optional git pathspec, e.g. '*.py'",
                        },
                    }
                ),
                self.grep,
            ),
            ToolSpec(
                "list_files",
                "List repository files at head matching a glob.",
                strict_object({"glob": {"type": "string"}}),
                self.list_files,
            ),
            ToolSpec(
                "find_callers",
                "List resolved call sites of a symbol by full dotted name "
                "(e.g. 'pkg.module.func' or 'pkg.module.Class.method').",
                strict_object({"symbol": {"type": "string"}}),
                self.find_callers,
            ),
        ]
        if binding:
            specs.append(
                ToolSpec(
                    "check_binding",
                    "Deterministically check whether the call to `callee` at file:line still "
                    "binds to the callee's signature at head. Returns binds, fails (with "
                    "reason), or unknown.",
                    strict_object(
                        {
                            "callee": {"type": "string", "description": "Full dotted name"},
                            "file": {"type": "string"},
                            "line": {"type": "integer"},
                        }
                    ),
                    self.check_binding_tool,
                )
            )
        return specs + list(self.extra)

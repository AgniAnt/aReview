"""Check request and write logs while a flow runs (D6).

The tester runs in a network-isolated container. Each flow is told its scope,
and the monitor stops the run when its logs report a request outside the dev
server's origin or a write outside the workspace and artifact dir.

Logs a flow may write into ARTIFACT_DIR (JSON lines):
    requests.jsonl   {"method": "GET", "url": "http://127.0.0.1:8000/login", ...}
    writes.jsonl     {"path": "/abs/or/relative/path"}
A browser flow can produce requests.jsonl from its HAR or request events.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

REQUESTS_LOG = "requests.jsonl"
WRITES_LOG = "writes.jsonl"


def scope_note(base_url: str) -> str:
    """The instruction-style scope statement handed to every flow (AREVIEW_SCOPE)."""
    return (
        f"You should only access {base_url}. Do not contact any other host. "
        "Write files only under ARTIFACT_DIR or the workspace. "
        "Requests to other hosts or writes elsewhere end the run."
    )


@dataclass
class ScopeMonitor:
    artifact_dir: Path
    allowed_roots: list[Path]
    base_url: str
    violations: list[str] = field(default_factory=list)
    _offsets: dict[str, int] = field(default_factory=dict)

    def check(self, *, final: bool = False) -> list[str]:
        """Read new log lines since the last call; return (and keep) new violations."""
        new: list[str] = []
        expected = _origin(self.base_url)
        for line in self._new_lines(REQUESTS_LOG, final):
            url = _field(line, "url")
            if url is None:
                continue
            if not expected or _origin(url) != expected:
                new.append(f"request outside dev server origin: {url}")
        roots = [r.resolve() for r in (self.artifact_dir, *self.allowed_roots)]
        for line in self._new_lines(WRITES_LOG, final):
            raw = _field(line, "path")
            if raw is None:
                continue
            p = Path(raw)
            p = (p if p.is_absolute() else self.artifact_dir / p).resolve()
            if not any(p.is_relative_to(r) for r in roots):
                new.append(f"write outside workspace: {raw}")
        self.violations.extend(new)
        return new

    def _new_lines(self, name: str, final: bool) -> list[str]:
        path = self.artifact_dir / name
        if path.is_symlink() or not path.is_file():
            return []
        start = self._offsets.get(name, 0)
        with path.open("rb") as f:
            f.seek(start)
            data = f.read()
        # Only consume complete lines; a partly written last line is read next time.
        end = len(data) if final else data.rfind(b"\n") + 1
        self._offsets[name] = start + end
        return data[:end].decode("utf-8", "replace").splitlines()

    def finish(self) -> list[str]:
        """Final check after the flow exits, including an unterminated last line."""
        self.check(final=True)
        return self.violations


def _origin(url: str) -> tuple[str, str | None, int | None] | None:
    try:
        parts = urlsplit(url)
        if parts.username is None and parts.password is None:
            return parts.scheme, parts.hostname, parts.port
    except ValueError:
        pass
    return None


def _field(line: str, key: str) -> str | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    val = obj.get(key) if isinstance(obj, dict) else None
    return val if isinstance(val, str) else None

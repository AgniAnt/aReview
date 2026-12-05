"""A package mirror on loopback and one hand-built wheel, for the prewarm tests and the
container check. Standard library only, apart from running `uv lock`."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
import threading
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

PACKAGE = "areview-fixture-tiny-dep"
MODULE = PACKAGE.replace("-", "_")


@contextmanager
def static_mirror(root: Path, port: int = 0) -> Iterator[tuple[str, list[str]]]:
    seen: list[str] = []

    class Handler(SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            seen.append(self.path)

    server = ThreadingHTTPServer(("127.0.0.1", port), partial(Handler, directory=str(root)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def wheel(root: Path) -> str:
    name = f"{MODULE}-1.0.0-py3-none-any.whl"
    info = f"{MODULE}-1.0.0.dist-info"
    files = {
        f"{MODULE}/__init__.py": "VALUE = 1\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {PACKAGE}\nVersion: 1.0.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    record = "".join(
        f"{path},sha256={base64.urlsafe_b64encode(hashlib.sha256(t.encode()).digest()).decode().rstrip('=')},{len(t)}\n"
        for path, t in files.items()
    )
    files[f"{info}/RECORD"] = record + f"{info}/RECORD,,\n"
    (root / "files").mkdir(parents=True)
    with zipfile.ZipFile(root / "files" / name, "w") as archive:
        for path, text in files.items():
            archive.writestr(path, text)
    digest = hashlib.sha256((root / "files" / name).read_bytes()).hexdigest()
    index = root / "simple" / PACKAGE
    index.mkdir(parents=True)
    (index / "index.html").write_text(
        f'<!doctype html><a href="../../files/{name}#sha256={digest}">{name}</a>\n'
    )
    return name


def uv_lock(project: Path, index: str, cache: Path) -> dict[str, str]:
    project.mkdir()
    (project / "pyproject.toml").write_text(
        '[project]\nname = "app"\nversion = "1.0.0"\nrequires-python = ">=3.12"\n'
        f'dependencies = ["{PACKAGE}==1.0.0"]\n'
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("UV_") and k != "VIRTUAL_ENV"}
    subprocess.run(
        ["uv", "lock", "--no-config", "--default-index", index],
        cwd=project,
        env={**env, "UV_CACHE_DIR": str(cache)},
        check=True,
        capture_output=True,
    )
    return {name: (project / name).read_text() for name in ("pyproject.toml", "uv.lock")}

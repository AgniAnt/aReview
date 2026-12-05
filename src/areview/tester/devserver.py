"""Start the app from a checkout, wait until it answers, stop it cleanly.

The server runs in its own process group so `stop()` kills it and every child it
spawned. Its output goes to a log file in the artifact dir. It is told to bind
127.0.0.1 (HOST) on the chosen PORT, and readiness is only ever polled on localhost.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from contextlib import closing, suppress
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from types import TracebackType

from areview.tester.config import AppSpec, expand
from areview.tester.prewarm import PACKAGE_CACHE_ENV, PrewarmError, offline_cache

LOCALHOST = "127.0.0.1"
# Variables the app and flows may see. Everything else (tokens, API keys) stays out (D6).
BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "SYSTEMROOT", "USER")


class DevServerError(RuntimeError):
    pass


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((LOCALHOST, 0))
        port: int = s.getsockname()[1]
        return port


def child_env(extra: dict[str, str], passthrough: list[str] | None = None) -> dict[str, str]:
    """A minimal environment: no inherited secrets, only named variables pass through."""
    env = {k: os.environ[k] for k in (*BASE_ENV, *(passthrough or [])) if k in os.environ}
    env.update(extra)
    return env


def _install_argv(command: str, checkout: Path) -> list[str]:
    argv = expand(command)
    if argv[-1:] == ["--offline"]:
        argv.pop()
    locks: tuple[str, ...]
    if argv == ["npm", "ci"]:
        locks = ("package-lock.json", "npm-shrinkwrap.json")
    elif argv in (["uv", "sync", "--frozen"], ["uv", "sync", "--locked"]):
        locks = ("uv.lock",)
    else:
        raise DevServerError("install must use npm ci or uv sync with --frozen or --locked")
    if not any(
        (checkout / name).is_file() and not (checkout / name).is_symlink() for name in locks
    ):
        raise DevServerError(f"install requires a committed lockfile ({', '.join(locks)})")
    return [*argv, "--offline"]


def run_install(spec: AppSpec, checkout: Path, log_path: Path) -> None:
    """Install pinned dependencies from the local cache, inside the tester sandbox."""
    if not spec.install:
        return
    argv = _install_argv(spec.install, checkout)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("wb") as log:
        try:
            with offline_cache(argv, os.environ.get(PACKAGE_CACHE_ENV)) as cache_env:
                proc = subprocess.Popen(
                    argv,
                    cwd=checkout,
                    env=child_env(cache_env, spec.env_passthrough),
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    returncode = proc.wait(timeout=spec.install_timeout)
                finally:
                    kill_group(proc)
        except (OSError, PrewarmError, subprocess.TimeoutExpired) as e:
            raise DevServerError(f"install failed: {e}") from e
    if returncode:
        raise DevServerError(f"install exited {returncode}; see {log_path}")


class DevServer:
    """Context manager: `with DevServer(spec, checkout, log) as srv: srv.base_url`."""

    def __init__(self, spec: AppSpec, checkout: Path, log_path: Path) -> None:
        self.spec = spec
        self.checkout = checkout
        self.log_path = log_path
        self.port = spec.port or free_port()
        self.base_url = f"http://{LOCALHOST}:{self.port}"
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = self.log_path.open("ab")  # one log across restarts
        argv = expand(self.spec.command, port=str(self.port), base_url=self.base_url)
        env = child_env(
            {"PORT": str(self.port), "HOST": LOCALHOST, "BASE_URL": self.base_url},
            self.spec.env_passthrough,
        )
        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=self.checkout,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,  # own process group, so stop() reaches children
            )
        except OSError as e:
            log.close()
            raise DevServerError(f"could not start dev server: {e}") from e
        log.close()  # the child holds its own descriptor
        try:
            self._wait_ready()
        except BaseException:
            self.stop()
            raise

    def _wait_ready(self) -> None:
        assert self.proc is not None
        url = self.base_url + self.spec.ready_path
        deadline = time.monotonic() + self.spec.ready_timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise DevServerError(
                    f"dev server exited {self.proc.returncode} before ready; see {self.log_path}"
                )
            try:
                with closing(HTTPConnection(LOCALHOST, self.port, timeout=1)) as conn:
                    conn.request("GET", self.spec.ready_path)
                    if conn.getresponse().status < 500:
                        return
            except (HTTPException, OSError):
                pass
            time.sleep(0.05)
        raise DevServerError(f"dev server not ready at {url} after {self.spec.ready_timeout}s")

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        kill_group(proc)

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def __enter__(self) -> DevServer:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()


def kill_group(proc: subprocess.Popen[bytes], grace: float = 3.0) -> None:
    """SIGTERM the process group, then SIGKILL it if it lingers."""
    pgid = proc.pid  # started with start_new_session=True, so it leads its own group
    with suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)  # children that ignored SIGTERM or outlived the leader
    if proc.poll() is None:
        proc.kill()
        proc.wait()

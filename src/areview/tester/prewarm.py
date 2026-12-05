"""Fill the tester's package cache ahead of time from a pinned mirror (plan §8, Q29).

This is an operator step, run when the target branch's lockfile changes. It is the
only part of the tester that uses the network, and pull requests never reach it:

- the inputs are the manifest and lockfile of a commit already on a trusted branch,
  and nothing else from the repository;
- every URL in the lockfile must be on the mirror (or a host the operator lists), and
  every artifact must carry a hash;
- installers run with package scripts and source builds off, in an empty directory,
  with an environment that holds no tokens.

PR checkouts are then installed offline, from a copy of that cache, in the tester
container with `--network none`. A lockfile that needs something else fails there.

The checks above limit what is asked for. They cannot see where a mirror redirects,
so run this step where the mirror is the only reachable host.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from areview.impact.git import Repo

PACKAGE_CACHE_ENV = "AREVIEW_PACKAGE_CACHE"  # set in a prewarmed tester image
MARKER = "areview-prewarm.json"
NPM_LOCKS = ("npm-shrinkwrap.json", "package-lock.json")  # npm prefers the shrinkwrap
UV_LOCK = "uv.lock"
INPUT_NAMES = ("package.json", *NPM_LOCKS, "pyproject.toml", UV_LOCK)
# npm rewrites this host to the configured registry, so lockfiles that name it are
# fetched from the mirror.
NPM_REWRITTEN_HOST = "registry.npmjs.org"
NPM_HASHES = ("sha256-", "sha384-", "sha512-")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
CONTEXT_CACHE = "/opt/areview-cache"
CONTEXT_INPUTS = "/opt/areview-inputs"


class PrewarmError(ValueError):
    pass


@dataclass(frozen=True)
class Mirror:
    url: str
    extra_hosts: tuple[str, ...] = ()  # other hosts a lockfile may name, e.g. a file CDN

    def __post_init__(self) -> None:
        _check_url(self.url, None, "mirror")

    @property
    def hosts(self) -> frozenset[str]:
        return frozenset(h.lower() for h in (urlsplit(self.url).netloc, *self.extra_hosts))


@dataclass(frozen=True)
class Plan:
    files: Mapping[str, str]  # name -> text: manifests and lockfiles only
    packages: Mapping[str, int] = field(default_factory=dict)  # ecosystem -> artifacts

    def summary(self) -> dict[str, Any]:
        digests = {n: hashlib.sha256(t.encode()).hexdigest() for n, t in sorted(self.files.items())}
        return {"packages": dict(self.packages), "inputs": digests}


# --- inputs ----------------------------------------------------------------------


def inputs_from_commit(repo: Repo, ref: str, trusted_branch: str) -> dict[str, str]:
    """Manifests and lockfiles at `ref`, which must already be on `trusted_branch`."""
    sha = repo.resolve(ref)
    if not repo.is_ancestor(sha, repo.resolve(trusted_branch)):
        raise PrewarmError(
            f"{ref} is not on {trusted_branch}; prewarm only from commits already merged there"
        )
    found = {name: repo.show(sha, name) for name in INPUT_NAMES}
    return {name: text for name, text in found.items() if text is not None}


def inputs_from_dir(directory: Path) -> dict[str, str]:
    """The same files from a directory `write_context` produced."""
    return {
        name: (directory / name).read_text()
        for name in INPUT_NAMES
        if (directory / name).is_file() and not (directory / name).is_symlink()
    }


# --- validation ------------------------------------------------------------------


def plan(files: Mapping[str, str], mirror: Mirror) -> Plan:
    keep: dict[str, str] = {}
    packages: dict[str, int] = {}
    npm_lock = next((n for n in NPM_LOCKS if n in files), None)
    try:
        if npm_lock is not None:
            manifest = _required(files, "package.json", npm_lock)
            packages["npm"] = _check_npm(json.loads(manifest), json.loads(files[npm_lock]), mirror)
            keep |= {"package.json": manifest, npm_lock: files[npm_lock]}
        if UV_LOCK in files:
            manifest = _required(files, "pyproject.toml", UV_LOCK)
            packages["uv"] = _check_uv(
                tomllib.loads(manifest), tomllib.loads(files[UV_LOCK]), mirror
            )
            keep |= {"pyproject.toml": manifest, UV_LOCK: files[UV_LOCK]}
    except (json.JSONDecodeError, tomllib.TOMLDecodeError) as e:
        raise PrewarmError(f"unreadable manifest or lockfile: {e}") from e
    if not packages:
        raise PrewarmError(f"no committed lockfile ({', '.join((*NPM_LOCKS, UV_LOCK))})")
    return Plan(keep, packages)


def _required(files: Mapping[str, str], name: str, lock: str) -> str:
    if name not in files:
        raise PrewarmError(f"{lock} needs {name} beside it")
    return files[name]


def _check_url(url: str, hosts: frozenset[str] | None, what: str) -> None:
    parts = urlsplit(url)
    secure = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in LOOPBACK)
    if not secure or not parts.hostname:
        raise PrewarmError(f"{what} must be an https URL (http only on loopback): {url}")
    if parts.username is not None or parts.password is not None:
        raise PrewarmError(f"{what} must not carry credentials")
    if hosts is not None and parts.netloc.lower() not in hosts:
        raise PrewarmError(
            f"{what} is on {parts.netloc}, which is neither the mirror nor an allowed host"
        )


def _check_npm(manifest: Any, lock: Any, mirror: Mirror) -> int:
    if not isinstance(manifest, dict) or not isinstance(lock, dict):
        raise PrewarmError("package.json and its lockfile must be JSON objects")
    if manifest.get("workspaces"):
        raise PrewarmError("npm workspaces are not supported")
    entries = lock.get("packages")
    if lock.get("lockfileVersion") not in (2, 3) or not isinstance(entries, dict):
        raise PrewarmError("npm lockfileVersion 2 or 3 is required")
    hosts = mirror.hosts | {NPM_REWRITTEN_HOST}
    count = 0
    for key, entry in entries.items():
        if key == "" or (isinstance(entry, dict) and entry.get("inBundle")):
            continue  # the project itself, or shipped inside its parent's tarball
        if not isinstance(entry, dict) or entry.get("link"):
            raise PrewarmError(f"{key}: linked or malformed entries are not supported")
        resolved, integrity = entry.get("resolved"), entry.get("integrity")
        if not isinstance(resolved, str):
            raise PrewarmError(f"{key}: no resolved URL")
        _check_url(resolved, hosts, f"{key}: resolved URL")
        if not isinstance(integrity, str) or not integrity.startswith(NPM_HASHES):
            raise PrewarmError(f"{key}: no sha256 or stronger integrity hash")
        count += 1
    return count


def _check_uv(manifest: dict[str, Any], lock: dict[str, Any], mirror: Mirror) -> int:
    if manifest.get("tool", {}).get("uv", {}).get("workspace"):
        raise PrewarmError("uv workspaces are not supported")
    count = 0
    for package in lock.get("package", []):
        name, source = package.get("name", "?"), package.get("source", {})
        if source in ({"virtual": "."}, {"editable": "."}):
            continue  # the project itself; it is neither fetched nor built here
        if set(source) != {"registry"}:
            raise PrewarmError(
                f"{name}: only registry packages are supported, not {sorted(source)}"
            )
        # uv fetches the URLs in a frozen lockfile as written: lock against the mirror.
        _check_url(str(source["registry"]), mirror.hosts, f"{name}: registry")
        wheels = package.get("wheels", [])
        if not wheels:
            raise PrewarmError(f"{name}: no wheel; prewarm does not build source distributions")
        for artifact in (*wheels, *([package["sdist"]] if "sdist" in package else [])):
            _check_url(str(artifact.get("url", "")), mirror.hosts, f"{name}: artifact URL")
            if not str(artifact.get("hash", "")).startswith("sha256:"):
                raise PrewarmError(f"{name}: an artifact has no sha256 hash")
        count += 1
    return count


# --- filling the cache -----------------------------------------------------------


def _installer(ecosystem: str, mirror: Mirror, cache: Path, scratch: Path) -> list[str]:
    if ecosystem == "npm":
        return [
            "npm",
            "ci",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            f"--cache={cache / 'npm'}",
            f"--registry={mirror.url}",
            "--replace-registry-host=npmjs",
            f"--userconfig={scratch / 'user.npmrc'}",
            f"--globalconfig={scratch / 'global.npmrc'}",
        ]
    return ["uv", "sync", "--frozen", "--no-install-project", "--no-build", "--no-config"]


def _installer_env(cache: Path, scratch: Path) -> dict[str, str]:
    """Nothing is inherited beyond what finds the tools: no tokens, proxies, or settings."""
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT") if k in os.environ}
    env |= {
        "HOME": str(scratch / "home"),
        "UV_CACHE_DIR": str(cache / "uv"),
        "UV_PROJECT_ENVIRONMENT": str(scratch / "venv"),
        "UV_PYTHON": sys.executable,  # resolve wheels for the interpreter the tester runs
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_KEYRING_PROVIDER": "disabled",
        "UV_LINK_MODE": "copy",
    }
    return env


def fill(prepared: Plan, mirror: Mirror, cache: Path, timeout: float = 900.0) -> dict[str, Any]:
    """Download everything the lockfiles name into `cache`, which must start empty."""
    cache = cache.resolve()
    if cache.exists() and any(cache.iterdir()):
        raise PrewarmError(f"{cache} is not empty; prewarm into a fresh directory")
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="areview-prewarm-") as tmp:
        scratch = Path(tmp)
        (scratch / "home").mkdir()
        for ecosystem in prepared.packages:
            project = scratch / ecosystem
            project.mkdir()
            for name, text in prepared.files.items():
                (project / name).write_text(text)
            argv = _installer(ecosystem, mirror, cache, scratch)
            try:
                proc = subprocess.run(
                    argv,
                    cwd=project,
                    env=_installer_env(cache, scratch),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                raise PrewarmError(f"{ecosystem} prewarm could not run: {e}") from e
            if proc.returncode:
                tail = (proc.stderr or proc.stdout).strip()[-2000:]
                raise PrewarmError(f"{ecosystem} prewarm exited {proc.returncode}: {tail}")
    record = {"mirror": mirror.url, **prepared.summary()}
    (cache / MARKER).write_text(json.dumps(record, indent=2) + "\n")
    for path in (cache, *cache.rglob("*")):  # the tester reads it as another user
        if not path.is_symlink():
            path.chmod(path.stat().st_mode | (0o555 if path.is_dir() else 0o444))
    return record


# --- image build context ---------------------------------------------------------


def write_context(
    prepared: Plan, mirror: Mirror, directory: Path, base_image: str = "areview-tester:latest"
) -> None:
    """A Docker build context that bakes the cache into a tester image. It contains
    the manifests and lockfiles only, and repeats the checks inside the build."""
    if directory.exists() and any(directory.iterdir()):
        raise PrewarmError(f"{directory} is not empty; choose a fresh directory")
    inputs = directory / "inputs"
    inputs.mkdir(parents=True)
    for name, text in prepared.files.items():
        (inputs / name).write_text(text)
    command = ["areview", "tester", "prewarm", "--inputs", CONTEXT_INPUTS]
    command += ["--mirror", mirror.url, "--cache-dir", CONTEXT_CACHE]
    for host in mirror.extra_hosts:
        command += ["--allow-host", host]
    (directory / "Dockerfile").write_text(
        "# Written by `areview tester prewarm --context`. Build where the pinned mirror is\n"
        "# the only reachable host. npm lockfiles need a BASE that has Node and npm.\n"
        f"ARG BASE={base_image}\n"
        "FROM ${BASE}\n"
        "USER root\n"
        f"COPY inputs/ {CONTEXT_INPUTS}/\n"
        f"RUN {json.dumps(command)}\n"
        f"ENV {PACKAGE_CACHE_ENV}={CONTEXT_CACHE}\n"
        "USER 10001:10001\n"
    )


# --- using the cache (inside the tester, offline) --------------------------------


@contextmanager
def offline_cache(argv: Sequence[str], source: str | None) -> Iterator[dict[str, str]]:
    """Environment that points an offline install at a private copy of the prewarmed
    cache. The image's copy is read-only; installers need to write beside it, and one
    side's install must not be able to change what the next one reads."""
    if not source:
        yield {}
        return
    root = Path(source)
    try:
        mirror = str(json.loads((root / MARKER).read_text())["mirror"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise PrewarmError(f"{PACKAGE_CACHE_ENV}={source} is not a prewarmed cache: {e}") from e
    ecosystem = Path(argv[0]).name
    with tempfile.TemporaryDirectory(prefix="areview-cache-", ignore_cleanup_errors=True) as tmp:
        private = Path(tmp) / ecosystem
        if (root / ecosystem).is_dir():
            shutil.copytree(root / ecosystem, private, symlinks=True)
            for path in (private, *private.rglob("*")):
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o200)
        if ecosystem == "npm":
            # The same registry setting as the prewarm, so npm computes the same keys.
            yield {"npm_config_cache": str(private), "npm_config_registry": mirror}
        else:
            yield {"UV_CACHE_DIR": str(private), "UV_LINK_MODE": "copy"}

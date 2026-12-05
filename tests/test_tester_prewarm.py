"""Prewarming from a pinned mirror, then installing offline.

The end-to-end tests run the real npm and uv against a mirror on loopback that serves
one hand-built package, shut the mirror down, and install from the cache alone.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shutil
import tarfile
from pathlib import Path

import pytest

from areview.cli import main
from areview.tester import prewarm
from areview.tester.config import AppSpec
from areview.tester.devserver import DevServerError, run_install
from tests.conftest import MakeRepo
from tests.mirror_fixture import MODULE, PACKAGE, static_mirror, uv_lock, wheel

MIRROR = prewarm.Mirror("https://mirror.example/simple")


def npm_tarball(root: Path) -> tuple[str, str]:
    """A package whose install script would leave a marker if anything ran it."""
    files = {
        "package.json": json.dumps(
            {
                "name": PACKAGE,
                "version": "1.0.0",
                "scripts": {"postinstall": "node -e \"require('fs').writeFileSync('RAN','')\""},
            }
        ),
        "index.js": "module.exports = 1\n",
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(f"package/{name}")
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
    path = f"{PACKAGE}/-/{PACKAGE}-1.0.0.tgz"
    (root / path).parent.mkdir(parents=True)
    (root / path).write_bytes(buffer.getvalue())
    digest = base64.b64encode(hashlib.sha512(buffer.getvalue()).digest()).decode()
    return path, f"sha512-{digest}"


def npm_files(resolved: str, integrity: str) -> dict[str, str]:
    manifest = {"name": "app", "version": "1.0.0", "dependencies": {PACKAGE: "1.0.0"}}
    entry = {"version": "1.0.0", "resolved": resolved, "integrity": integrity}
    lock = {
        "name": "app",
        "version": "1.0.0",
        "lockfileVersion": 3,
        "requires": True,
        "packages": {"": manifest, f"node_modules/{PACKAGE}": {**entry, "hasInstallScript": True}},
    }
    return {"package.json": json.dumps(manifest), "package-lock.json": json.dumps(lock)}


def checkout_with(root: Path, files: dict[str, str]) -> Path:
    root.mkdir()
    for name, text in files.items():
        (root / name).write_text(text)
    return root


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is not installed")
@pytest.mark.parametrize("lock_names_public_registry", [False, True])
def test_npm_prewarm_then_offline_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_names_public_registry: bool
) -> None:
    served = tmp_path / "mirror"
    served.mkdir()
    path, integrity = npm_tarball(served)
    cache = tmp_path / "cache"
    with static_mirror(served) as (url, seen):
        # npm rewrites its public registry to the mirror, so such lockfiles work too.
        origin = "https://registry.npmjs.org" if lock_names_public_registry else url
        files = npm_files(f"{origin}/{path}", integrity)
        mirror = prewarm.Mirror(url)
        record = prewarm.fill(prewarm.plan(files, mirror), mirror, cache)
    assert record["packages"] == {"npm": 1}
    assert f"/{path}" in seen
    assert not list(tmp_path.rglob("RAN"))  # package scripts did not run at prewarm

    spec = AppSpec(command="x", install="npm ci")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # no other npm cache to fall back on
    cold = checkout_with(tmp_path / "cold", files)
    with pytest.raises(DevServerError, match="install"):
        run_install(spec, cold, tmp_path / "cold.log")
    before = sorted(p.relative_to(cache) for p in cache.rglob("*"))
    monkeypatch.setenv(prewarm.PACKAGE_CACHE_ENV, str(cache))
    warm = checkout_with(tmp_path / "warm", files)
    run_install(spec, warm, tmp_path / "warm.log")
    assert (warm / "node_modules" / PACKAGE / "index.js").is_file()
    assert sorted(p.relative_to(cache) for p in cache.rglob("*")) == before  # a private copy

    # A pull request that needs something the trusted lockfile did not: it fails offline.
    other = npm_files(f"{origin}/{path}", "sha512-" + base64.b64encode(b"x" * 64).decode())
    with pytest.raises(DevServerError, match="install exited"):
        run_install(spec, checkout_with(tmp_path / "other", other), tmp_path / "other.log")


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")
def test_uv_prewarm_from_a_merged_commit_then_offline_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_repo: MakeRepo,
    capsys: pytest.CaptureFixture[str],
) -> None:
    served = tmp_path / "mirror"
    wheel(served)
    cache = tmp_path / "cache"
    with static_mirror(served) as (url, seen):
        files = uv_lock(tmp_path / "project", f"{url}/simple", tmp_path / "lock-cache")
        repo, base, head = make_repo({**files, "app.py": "print(1)\n"}, {"app.py": "print(2)\n"})
        repo.git("branch", "-f", "trusted", base)
        argv = ["tester", "prewarm", "--repo", str(repo.path), "--mirror", f"{url}/simple"]
        argv += ["--trusted-branch", "trusted"]
        seen.clear()
        assert main([*argv, "--ref", head, "--cache-dir", str(cache)]) == 2  # unmerged
        assert "not on trusted" in capsys.readouterr().err
        assert not seen and not cache.exists()
        assert main([*argv, "--ref", base, "--cache-dir", str(cache)]) == 0
        assert any(p.endswith(".whl") for p in seen)
        context = tmp_path / "context"
        assert main([*argv, "--ref", base, "--context", str(context)]) == 0
    capsys.readouterr()

    # The build context holds the manifest and lockfile only, never repository code.
    shipped = sorted(p.relative_to(context).as_posix() for p in context.rglob("*") if p.is_file())
    assert shipped == ["Dockerfile", "inputs/pyproject.toml", "inputs/uv.lock"]
    dockerfile = (context / "Dockerfile").read_text()
    assert f"ENV {prewarm.PACKAGE_CACHE_ENV}=/opt/areview-cache" in dockerfile
    assert dockerfile.rstrip().endswith("USER 10001:10001")
    assert prewarm.inputs_from_dir(context / "inputs") == files

    spec = AppSpec(command="x", install="uv sync --frozen")
    for name in [n for n in os.environ if n.startswith("UV_") or n == "VIRTUAL_ENV"]:
        monkeypatch.delenv(name)
    # The mirror is gone and this user's own cache never saw it.
    with pytest.raises(DevServerError, match="install exited"):
        run_install(spec, checkout_with(tmp_path / "cold", files), tmp_path / "cold.log")
    assert PACKAGE in (tmp_path / "cold.log").read_text()
    monkeypatch.setenv(prewarm.PACKAGE_CACHE_ENV, str(cache))
    warm = checkout_with(tmp_path / "warm", files)
    run_install(spec, warm, tmp_path / "warm.log")
    assert list(warm.glob(f".venv/lib/*/site-packages/{MODULE}/__init__.py"))


def test_a_cache_without_a_marker_fails_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(prewarm.PACKAGE_CACHE_ENV, str(tmp_path / "nothing"))
    checkout = checkout_with(tmp_path / "co", {"uv.lock": ""})
    with pytest.raises(DevServerError, match="not a prewarmed cache"):
        run_install(AppSpec(command="x", install="uv sync --frozen"), checkout, tmp_path / "log")


@pytest.mark.parametrize(
    "url",
    ["http://mirror.example/simple", "https://user:secret@mirror.example/", "file:///tmp/m", "m"],
)
def test_mirror_must_be_https_without_credentials(url: str) -> None:
    with pytest.raises(prewarm.PrewarmError):
        prewarm.Mirror(url)


GOOD = ("https://mirror.example/t.tgz", "sha512-abc")


@pytest.mark.parametrize(
    ("resolved", "integrity", "message"),
    [
        ("https://elsewhere.example/t.tgz", GOOD[1], "neither the mirror"),
        ("git+ssh://git@github.com/a/b.git", GOOD[1], "https"),
        ("file:../local", GOOD[1], "https"),
        ("http://mirror.example/t.tgz", GOOD[1], "https"),
        (GOOD[0], "sha1-abc", "integrity"),
        (GOOD[0], "", "integrity"),
    ],
)
def test_npm_lockfile_is_held_to_the_mirror_and_hashes(
    resolved: str, integrity: str, message: str
) -> None:
    assert prewarm.plan(npm_files(*GOOD), MIRROR).packages == {"npm": 1}
    with pytest.raises(prewarm.PrewarmError, match=message):
        prewarm.plan(npm_files(resolved, integrity), MIRROR)


def test_npm_links_and_workspaces_are_refused() -> None:
    files = npm_files(*GOOD)
    lock = json.loads(files["package-lock.json"])
    lock["packages"]["node_modules/local"] = {"link": True, "resolved": "packages/local"}
    with pytest.raises(prewarm.PrewarmError, match="linked"):
        prewarm.plan({**files, "package-lock.json": json.dumps(lock)}, MIRROR)
    manifest = {**json.loads(files["package.json"]), "workspaces": ["packages/*"]}
    with pytest.raises(prewarm.PrewarmError, match="workspaces"):
        prewarm.plan({**files, "package.json": json.dumps(manifest)}, MIRROR)


def uv_files(source: str, artifacts: str) -> dict[str, str]:
    return {
        "pyproject.toml": '[project]\nname = "app"\nversion = "1"\n',
        "uv.lock": '[[package]]\nname = "app"\nsource = { virtual = "." }\n'
        f'[[package]]\nname = "dep"\nversion = "1"\nsource = {source}\n{artifacts}\n',
    }


REGISTRY = '{ registry = "https://mirror.example/simple" }'
WHEEL = 'wheels = [{ url = "https://mirror.example/d.whl", hash = "sha256:ab" }]'


@pytest.mark.parametrize(
    ("source", "artifacts", "message"),
    [
        ('{ git = "https://mirror.example/r" }', WHEEL, "only registry packages"),
        ('{ directory = "../x" }', WHEEL, "only registry packages"),
        ('{ registry = "https://pypi.org/simple" }', WHEEL, "neither the mirror"),
        (REGISTRY, 'sdist = { url = "https://mirror.example/d.tgz", hash = "sha256:a" }', "wheel"),
        (REGISTRY, WHEEL.replace("mirror.example/d", "elsewhere.example/d"), "neither"),
        (REGISTRY, WHEEL.replace("sha256:ab", "md5:ab"), "sha256"),
    ],
)
def test_uv_lockfile_is_held_to_the_mirror_and_wheels(
    source: str, artifacts: str, message: str
) -> None:
    assert prewarm.plan(uv_files(REGISTRY, WHEEL), MIRROR).packages == {"uv": 1}
    with pytest.raises(prewarm.PrewarmError, match=message):
        prewarm.plan(uv_files(source, artifacts), MIRROR)


def test_an_extra_host_must_be_listed() -> None:
    files = uv_files(REGISTRY, WHEEL.replace("mirror.example/d", "files.example/d"))
    with pytest.raises(prewarm.PrewarmError, match="neither"):
        prewarm.plan(files, MIRROR)
    assert prewarm.plan(files, prewarm.Mirror(MIRROR.url, ("files.example",))).packages


def test_nothing_to_prewarm_and_reused_directories_are_errors(tmp_path: Path) -> None:
    with pytest.raises(prewarm.PrewarmError, match="no committed lockfile"):
        prewarm.plan({"package.json": "{}"}, MIRROR)
    (tmp_path / "old").write_text("x")
    prepared = prewarm.plan(uv_files(REGISTRY, WHEEL), MIRROR)
    with pytest.raises(prewarm.PrewarmError, match="not empty"):
        prewarm.fill(prepared, MIRROR, tmp_path)
    with pytest.raises(prewarm.PrewarmError, match="not empty"):
        prewarm.write_context(prepared, MIRROR, tmp_path)

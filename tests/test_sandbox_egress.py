"""Egress preflight: exact probe commands, fail-closed outcomes, and the CLI."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from areview import cli
from areview.sandbox import egress
from areview.sandbox.egress import (
    HOST_PROBE,
    PROBE,
    host_listener,
    preflight,
    proxy_health_url,
)
from areview.sandbox.runner import SandboxConfig


class FakeRun:
    def __init__(
        self, outside_rc: int | Exception, proxy_rc: int | Exception, host_rc: int = 1
    ) -> None:
        self.rcs = {"outside": outside_rc, "proxy": proxy_rc, "host": host_rc}
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        assert kw["timeout"] and "env" not in kw
        kind = "proxy" if argv[-2].endswith("/healthz") else "outside"
        rc = self.rcs["host" if HOST_PROBE in argv else kind]
        if isinstance(rc, Exception):
            raise rc
        return subprocess.CompletedProcess(argv, rc, "", "")


def _probe_argv(cfg: SandboxConfig, name: str, url: str) -> list[str]:
    return [
        cfg.runtime,
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        cfg.network,
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        cfg.user,
        "--pids-limit",
        "64",
        "--memory",
        "256m",
        cfg.image,
        "python",
        "-c",
        PROBE,
        url,
        "5.0",
    ]


def test_builds_exact_probes_and_passes() -> None:
    cfg = SandboxConfig(network="rev-net", proxy_url="http://proxy:8780/v1")
    run = FakeRun(outside_rc=1, proxy_rc=0)
    result = preflight(cfg, run=run)
    assert result.ok and result.outside_blocked and result.proxy_reachable
    outside, proxy, host = run.calls
    assert host[4].startswith("areview-preflight-host-") and HOST_PROBE in host
    assert host[host.index("--network") + 1] == "rev-net"
    assert outside == _probe_argv(cfg, outside[4], "https://example.com")
    assert proxy == _probe_argv(cfg, proxy[4], "http://proxy:8780/healthz")
    assert outside[4].startswith("areview-preflight-out-")
    assert proxy[4].startswith("areview-preflight-proxy-")


def test_fails_closed_when_outside_host_reachable() -> None:
    result = preflight(SandboxConfig(), run=FakeRun(outside_rc=0, proxy_rc=0))
    assert not result.ok and not result.outside_blocked
    assert "https://example.com is reachable" in result.detail


def test_fails_when_proxy_unreachable() -> None:
    result = preflight(SandboxConfig(), run=FakeRun(outside_rc=1, proxy_rc=1))
    assert not result.ok and result.outside_blocked and not result.proxy_reachable


@pytest.mark.parametrize(
    "outside",
    [125, 127, subprocess.TimeoutExpired(["docker"], 60), FileNotFoundError("docker")],
)
def test_fails_closed_when_probe_cannot_run(outside: int | Exception) -> None:
    result = preflight(SandboxConfig(), run=FakeRun(outside_rc=outside, proxy_rc=0))
    assert not result.ok and not result.outside_blocked


def test_configurable_outside_host_and_runtime() -> None:
    cfg = SandboxConfig(runtime="podman", outside_url="https://pypi.org/simple/")
    run = FakeRun(1, 0)
    assert preflight(cfg, run=run).ok
    assert run.calls[0][0] == "podman"
    assert run.calls[0][-2] == "https://pypi.org/simple/"


@pytest.mark.parametrize("host_rc", [0, 2, 125])
def test_fails_closed_when_worker_host_is_reachable_or_unknown(host_rc: int) -> None:
    result = preflight(SandboxConfig(), run=FakeRun(1, 0, host_rc=host_rc))
    assert not result.ok and not result.host_blocked
    assert ("isolated" in result.detail) is (host_rc == 0)


def test_host_probe_can_be_disabled() -> None:
    run = FakeRun(1, 0, host_rc=0)
    assert preflight(SandboxConfig(host_probe=False), run=run).ok
    assert len(run.calls) == 2


@pytest.mark.parametrize(("serve", "expected"), [(True, 0), (False, 1)])
def test_host_probe_script_semantics(tmp_path: Path, serve: bool, expected: int) -> None:
    """A routing table whose subnet holds 127.0.0.1 stands in for the host bridge."""
    routes = tmp_path / "route"
    routes.write_text("Iface Destination Gateway\neth0 0000007F 00000000\n")
    script = HOST_PROBE.replace("/proc/net/route", str(routes))
    with host_listener() as (port, nonce):
        want = nonce if serve else "not-the-listener"
        proc = subprocess.run(
            ["python3", "-c", script, str(port), want, "1"], capture_output=True, check=False
        )
    assert proc.returncode == expected


def test_host_probe_script_without_a_subnet_is_not_a_pass(tmp_path: Path) -> None:
    routes = tmp_path / "route"
    routes.write_text("Iface Destination Gateway\n")
    script = HOST_PROBE.replace("/proc/net/route", str(routes))
    proc = subprocess.run(
        ["python3", "-c", script, "9", "n", "1"], capture_output=True, check=False
    )
    assert proc.returncode == 2


def test_proxy_health_url() -> None:
    assert proxy_health_url("http://areview-proxy:8780/v1") == "http://areview-proxy:8780/healthz"


def test_probe_script_semantics() -> None:
    """Run the probe script locally against an unroutable address: it must exit 1."""
    proc = subprocess.run(
        ["python3", "-c", PROBE, "http://127.0.0.1:9/", "1"], capture_output=True, check=False
    )
    assert proc.returncode == 1


def test_cli_preflight_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conf = tmp_path / "areview.toml"
    conf.write_text('[sandbox]\nnetwork = "rev"\nruntime = "podman"\n')
    run = FakeRun(outside_rc=0, proxy_rc=0)
    monkeypatch.setattr(egress.subprocess, "run", run)
    assert cli.main(["sandbox", "preflight", "--config", str(conf)]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["outside_blocked"] is False
    assert run.calls[0][:2] == ["podman", "run"]


def test_cli_registers_sandbox_commands() -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["sandbox", "run", "--base", "a", "--head", "b", "--local"])
    assert args.local and args.mode == "deterministic"
    args = parser.parse_args(["sandbox", "proxy", "--port", "9000"])
    assert args.port == 9000 and args.admin_host == "127.0.0.1"


def test_cli_proxy_requires_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "AREVIEW_UPSTREAM_BASE_URL",
        "AREVIEW_UPSTREAM_API_KEY",
        "AREVIEW_PROXY_ADMIN_SECRET",
    ):
        monkeypatch.delenv(k, raising=False)
    assert cli.main(["sandbox", "proxy"]) == 2

"""ContainerRunner / LocalRunner: exact container command, env hygiene, failure mapping.

Docker is never started: subprocess.run is replaced and the argv/env are asserted.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from areview.agent.review import ReviewOptions, review
from areview.runner import RunRequest
from areview.sandbox import runner as rmod
from areview.sandbox.egress import PreflightResult
from areview.sandbox.proxy import TokenBudget, TokenRegistry
from areview.sandbox.runner import (
    ContainerRunner,
    LocalRunner,
    SandboxConfig,
    load_run,
)
from areview.schema.ledger import Disposition, LedgerEntry
from areview.schema.result import Complete, Incomplete, IncompleteReason
from tests.conftest import MakeRepo

REAL_KEY = "sk-real-upstream-key"
HOST_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/worker",
    "DOCKER_HOST": "unix:///var/run/docker.sock",
    "AREVIEW_API_KEY": REAL_KEY,
    "OPENAI_API_KEY": REAL_KEY,
    "AREVIEW_UPSTREAM_API_KEY": REAL_KEY,
    "AREVIEW_BASE_URL": "https://api.example.com/v1",
    "GITHUB_TOKEN": "ghs_secret",
    "GH_TOKEN": "ghp_secret",
    "AREVIEW_GITHUB_PRIVATE_KEY": "-----BEGIN KEY-----",
    "AREVIEW_CHEAP_MODEL": "cheap-1",
    "AREVIEW_FRONTIER_MODEL": "frontier-1",
}
SECRETS = (REAL_KEY, "ghs_secret", "ghp_secret", "-----BEGIN KEY-----")

BUGGY = (
    {"pkg/m.py": "def f(a):\n    return a\n\ndef g():\n    return f(1)\n"},
    {"pkg/m.py": "def f(a, b):\n    return a + b\n\ndef g():\n    return f(1)\n"},
)


class Recorder:
    """Stands in for subprocess.run; `behave(argv, out_dir)` decides the outcome."""

    def __init__(self, behave: Callable[[list[str], Path | None], Any]) -> None:
        self.behave = behave
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], **kw: Any) -> Any:
        self.calls.append((list(argv), kw))
        return self.behave(argv, _mount_source(argv, "/out"))


def _mount_source(argv: list[str], target: str) -> Path | None:
    for i, a in enumerate(argv):
        if a == "--mount" and f"target={target}" in argv[i + 1]:
            for part in argv[i + 1].split(","):
                if part.startswith("source="):
                    return Path(part.removeprefix("source="))
    return None


def _patch(monkeypatch: pytest.MonkeyPatch, fake: Any) -> None:
    """Replace subprocess.run as the runner module sees it; git calls made by the
    in-process `review()` used to fabricate outputs keep the real one."""
    ns = SimpleNamespace(run=fake, TimeoutExpired=subprocess.TimeoutExpired)
    monkeypatch.setattr(rmod, "subprocess", ns)


def _proc(rc: int, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], rc, "", stderr)


class Issuer:
    def __init__(self) -> None:
        self.registry = TokenRegistry()
        self.minted: list[tuple[str, str]] = []
        self.revoked: list[str] = []

    def mint_token(self, run_id: str, budget: TokenBudget) -> str:
        tok = self.registry.mint_token(run_id, budget)
        self.minted.append((run_id, tok))
        return tok

    def revoke(self, run_id: str) -> None:
        self.registry.revoke(run_id)
        self.revoked.append(run_id)


def _ok_preflight(_: SandboxConfig) -> PreflightResult:
    return PreflightResult(True, True, True, "ok")


def _runner(issuer: Issuer | None = None, **cfg: Any) -> ContainerRunner:
    return ContainerRunner(
        SandboxConfig(**cfg),
        issuer or Issuer(),
        model_env=HOST_ENV,
        preflight=_ok_preflight,
        host_env=HOST_ENV,
    )


def _req(checkout: Path, mode: str = "agent", **kw: Any) -> RunRequest:
    return RunRequest(checkout=checkout, base="a" * 40, head="b" * 40, mode=mode, **kw)


def _write_review(make_repo: MakeRepo) -> Callable[[list[str], Path | None], Any]:
    repo, base, head = make_repo(*BUGGY)

    def behave(argv: list[str], out: Path | None) -> Any:
        assert out is not None
        review(repo, base, head, ReviewOptions(mode="deterministic")).save(out)
        return _proc(0)

    return behave


# --- command and env ------------------------------------------------------------


def test_container_command_has_every_isolation_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Recorder(lambda argv, out: _proc(2))
    _patch(monkeypatch, rec)
    issuer = Issuer()
    runner = _runner(issuer, cpus=1.5, memory="2g", pids_limit=128, timeout_s=120)
    runner.run(_req(tmp_path, pr_description="desc", prior_posted=frozenset({"fid1"})))

    (argv, kw) = rec.calls[0]
    run_id, token = issuer.minted[0]
    out, in_dir = _mount_source(argv, "/out"), _mount_source(argv, "/in")
    assert out is not None and in_dir is not None
    assert argv == [
        "docker",
        "run",
        "--rm",
        "--name",
        f"areview-{run_id}",
        "--network",
        "areview-review",
        "--read-only",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=512m",
        "--mount",
        f"type=bind,source={tmp_path.resolve()},target=/work,readonly",
        "--mount",
        f"type=bind,source={out},target=/out",
        "--mount",
        f"type=bind,source={in_dir},target=/in,readonly",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        "10001:10001",
        "--pids-limit",
        "128",
        "--memory",
        "2g",
        "--cpus",
        "1.5",
        "--workdir",
        "/tmp",
        "-e",
        "AREVIEW_API_KEY",
        "-e",
        "AREVIEW_BASE_URL",
        "-e",
        "AREVIEW_CHEAP_MODEL",
        "-e",
        "AREVIEW_FRONTIER_MODEL",
        "areview-review:latest",
        "areview",
        "review",
        "--mode",
        "agent",
        "--repo",
        "/work",
        "--base",
        "a" * 40,
        "--head",
        "b" * 40,
        "--out",
        "/out",
        "--max-findings",
        "10",
        "--prior-ledger",
        "/in/prior.json",
        "--pr-description",
        "/in/pr.txt",
        "--max-tokens",
        "2000000",
    ]
    assert kw["timeout"] == 120
    assert kw["env"] == {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/worker",
        "DOCKER_HOST": "unix:///var/run/docker.sock",
        "AREVIEW_BASE_URL": "http://areview-proxy:8780/v1",
        "AREVIEW_API_KEY": token,
        "AREVIEW_CHEAP_MODEL": "cheap-1",
        "AREVIEW_FRONTIER_MODEL": "frontier-1",
    }
    assert issuer.revoked == [run_id]  # token revoked after the run


def test_env_and_argv_never_carry_real_key_or_github_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Recorder(lambda argv, out: _proc(0))
    _patch(monkeypatch, rec)
    _runner().run(_req(tmp_path))
    argv, kw = rec.calls[0]
    blob = json.dumps([argv, kw["env"]])
    for secret in SECRETS:
        assert secret not in blob
    assert not any(k.startswith(("GITHUB", "GH_")) or "GITHUB" in k for k in kw["env"])
    assert kw["env"]["AREVIEW_API_KEY"].startswith("arv-")


def test_inputs_written_for_container(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def behave(argv: list[str], out: Path | None) -> Any:
        in_dir = _mount_source(argv, "/in")
        assert in_dir is not None
        seen["pr"] = (in_dir / "pr.txt").read_text()
        entries = [
            LedgerEntry.model_validate(e) for e in json.loads((in_dir / "prior.json").read_text())
        ]
        seen["prior"] = {e.finding_id for e in entries if e.disposition is Disposition.POSTED}
        return _proc(2)

    _patch(monkeypatch, Recorder(behave))
    _runner().run(_req(tmp_path, pr_description="hello", prior_posted=frozenset({"x", "y"})))
    assert seen == {"pr": "hello", "prior": {"x", "y"}}


def test_deterministic_mode_uses_no_network_and_no_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Recorder(lambda argv, out: _proc(2))
    _patch(monkeypatch, rec)
    issuer = Issuer()
    pf_calls: list[SandboxConfig] = []

    def pf(c: SandboxConfig) -> PreflightResult:
        pf_calls.append(c)
        return _ok_preflight(c)

    runner = ContainerRunner(SandboxConfig(), issuer, HOST_ENV, preflight=pf, host_env=HOST_ENV)
    runner.run(_req(tmp_path, mode="deterministic"))
    argv, kw = rec.calls[0]
    assert argv[argv.index("--network") + 1] == "none"
    assert "-e" not in argv and "--max-tokens" not in argv
    assert set(kw["env"]) == {"PATH", "HOME", "DOCKER_HOST"}
    assert issuer.minted == [] and pf_calls == []


def test_podman_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = Recorder(lambda argv, out: _proc(2))
    _patch(monkeypatch, rec)
    _runner(runtime="podman").run(_req(tmp_path))
    assert rec.calls[0][0][:2] == ["podman", "run"]


def test_config_rejects_root_and_unknown_runtime() -> None:
    with pytest.raises(ValueError):
        SandboxConfig(user="0:0")
    with pytest.raises(ValueError):
        SandboxConfig(user="root")
    with pytest.raises(ValueError):
        SandboxConfig(runtime="lxc")


# --- outcomes -------------------------------------------------------------------


def test_timeout_kills_container_and_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def behave(argv: list[str], out: Path | None) -> Any:
        if argv[1] == "run":
            raise subprocess.TimeoutExpired(argv, 5)
        return _proc(0)

    rec = Recorder(behave)
    _patch(monkeypatch, rec)
    issuer = Issuer()
    run = _runner(issuer, timeout_s=5).run(_req(tmp_path))
    assert isinstance(run.result, Incomplete)
    assert run.result.reason is IncompleteReason.TIMEOUT
    run_id = issuer.minted[0][0]
    assert rec.calls[1][0] == ["docker", "kill", f"areview-{run_id}"]
    assert REAL_KEY not in json.dumps(rec.calls[1][1]["env"])
    assert issuer.revoked == [run_id]


@pytest.mark.parametrize("rc", [1, 2, 125, 137])
def test_bad_exit_is_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: int) -> None:
    _patch(monkeypatch, Recorder(lambda a, o: _proc(rc, "boom")))
    run = _runner().run(_req(tmp_path))
    assert isinstance(run.result, Incomplete)
    assert run.result.reason is IncompleteReason.BRANCH_FAILED
    assert f"exited {rc}" in run.result.detail and "boom" in run.result.detail


def test_exit_zero_with_missing_output_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch(monkeypatch, Recorder(lambda a, o: _proc(0)))
    run = _runner().run(_req(tmp_path))
    assert isinstance(run.result, Incomplete)
    assert "missing result.json" in run.result.detail


def test_invalid_output_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_repo: MakeRepo
) -> None:
    good = _write_review(make_repo)

    def behave(argv: list[str], out: Path | None) -> Any:
        good(argv, out)
        assert out is not None
        (out / "result.json").write_text('{"bugs": [{"changed_file": "x"}]}')
        return _proc(0)

    _patch(monkeypatch, Recorder(behave))
    run = _runner().run(_req(tmp_path))
    assert isinstance(run.result, Incomplete)
    assert run.result.reason is IncompleteReason.BRANCH_FAILED
    assert run.ledger == []


def test_exit3_loads_incomplete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from areview.agent.review import ReviewRun

    def behave(argv: list[str], out: Path | None) -> Any:
        assert out is not None
        ReviewRun(
            Incomplete(IncompleteReason.BUDGET_REACHED, "429 from proxy"),
            usage={"calls": 3},
            trajectory_json='[{"stage": "analyze"}]',
        ).save(out)
        return _proc(3)

    _patch(monkeypatch, Recorder(behave))
    run = _runner().run(_req(tmp_path))
    assert run.result == Incomplete(IncompleteReason.BUDGET_REACHED, "429 from proxy")
    assert run.usage == {"calls": 3}
    assert json.loads(run.trajectory_json) == [{"stage": "analyze"}]


def test_exit_code_and_result_must_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_repo: MakeRepo
) -> None:
    good = _write_review(make_repo)

    def behave(argv: list[str], out: Path | None) -> Any:
        good(argv, out)
        return _proc(3)  # claims incomplete but wrote a complete result

    _patch(monkeypatch, Recorder(behave))
    run = _runner().run(_req(tmp_path))
    assert isinstance(run.result, Incomplete)
    assert "disagrees" in run.result.detail


def test_good_output_is_complete_with_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make_repo: MakeRepo
) -> None:
    _patch(monkeypatch, Recorder(_write_review(make_repo)))
    run = _runner().run(_req(tmp_path))
    assert isinstance(run.result, Complete)
    assert run.result.report.bugs, "the buggy fixture yields a deterministic finding"
    assert run.ledger and run.ledger[0].disposition is Disposition.POSTED
    assert run.impact is not None and "changed_symbols" in run.impact


def test_preflight_failure_refuses_to_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = Recorder(lambda a, o: _proc(0))
    _patch(monkeypatch, rec)
    issuer = Issuer()
    runner = ContainerRunner(
        SandboxConfig(),
        issuer,
        HOST_ENV,
        preflight=lambda c: PreflightResult(False, False, True, "outside reachable"),
        host_env=HOST_ENV,
    )
    run = runner.run(_req(tmp_path))
    assert isinstance(run.result, Incomplete)
    assert "preflight" in run.result.detail
    assert rec.calls == [] and issuer.minted == []


def test_agent_mode_without_issuer_or_failed_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = Recorder(lambda a, o: _proc(0))
    _patch(monkeypatch, rec)
    no_issuer = ContainerRunner(SandboxConfig(), None, HOST_ENV, _ok_preflight, HOST_ENV)
    assert isinstance(no_issuer.run(_req(tmp_path)).result, Incomplete)

    class Broken(Issuer):
        def mint_token(self, run_id: str, budget: TokenBudget) -> str:
            raise ConnectionError("proxy down")

    broken = ContainerRunner(SandboxConfig(), Broken(), HOST_ENV, _ok_preflight, HOST_ENV)
    run = broken.run(_req(tmp_path))
    assert isinstance(run.result, Incomplete) and "proxy down" in run.result.detail
    assert rec.calls == []


def test_load_run_round_trip(tmp_path: Path, make_repo: MakeRepo) -> None:
    repo, base, head = make_repo(*BUGGY)
    original = review(repo, base, head, ReviewOptions(mode="deterministic"))
    original.save(tmp_path)
    loaded = load_run(tmp_path)
    assert loaded.result == original.result
    assert loaded.ledger == original.ledger
    assert loaded.impact == original.impact


# --- LocalRunner ----------------------------------------------------------------


def test_local_runner_env_strips_credentials() -> None:
    env = LocalRunner().env(HOST_ENV)
    for k in ("GITHUB_TOKEN", "GH_TOKEN", "AREVIEW_UPSTREAM_API_KEY", "AREVIEW_GITHUB_PRIVATE_KEY"):
        assert k not in env
    assert env["AREVIEW_CHEAP_MODEL"] == "cheap-1"


def test_local_runner_end_to_end(tmp_path: Path, make_repo: MakeRepo) -> None:
    repo, base, head = make_repo(*BUGGY)
    req = RunRequest(checkout=repo.path, base=base, head=head, mode="deterministic")
    run = LocalRunner(timeout_s=120).run(req)
    assert isinstance(run.result, Complete), run.result
    assert run.result.report.bugs and run.ledger


def test_local_runner_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def behave(argv: list[str], out: Path | None) -> Any:
        raise subprocess.TimeoutExpired(argv, 1)

    _patch(monkeypatch, Recorder(behave))
    run = LocalRunner(timeout_s=1).run(_req(tmp_path, mode="deterministic"))
    assert isinstance(run.result, Incomplete)
    assert run.result.reason is IncompleteReason.TIMEOUT

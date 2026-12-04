"""Run the review pipeline out of process: in a disposable container (production) or
as a host subprocess (development). Both implement `areview.runner.ReviewRunner`.

The container gets (spec D6, plan §6.1):
- the checkout read-only at /work, a per-run input dir read-only at /in, a per-run
  output dir at /out, a fresh tmpfs /tmp, and a read-only root filesystem;
- no capabilities, no-new-privileges, a non-root user, pid/memory/cpu limits, and a
  wall-clock timeout after which it is killed;
- network: an internal network whose only reachable host is the model proxy (agent
  mode), or `none` (deterministic mode);
- env: the proxy URL, a short-lived per-run proxy token, model names. Never the real
  model key and never a GitHub credential.

Results come back as files in /out and are re-validated here. Any failure (bad exit,
timeout, missing or invalid output) becomes `Incomplete`, never an empty review (D13).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import ValidationError

from areview.agent.review import ReviewRun
from areview.context.untrusted import InjectionFlag
from areview.runner import RunRequest
from areview.sandbox.proxy import TokenBudget
from areview.schema.bugs import Bug, BugCategory, BugReport
from areview.schema.flows import FlowChoice
from areview.schema.ledger import Disposition, LedgerEntry, Verdict
from areview.schema.result import Complete, Incomplete, IncompleteReason, ReviewResult

log = logging.getLogger("areview.sandbox.runner")

EXIT_INCOMPLETE = 3  # areview review: review_incomplete
OUTPUT_FILES = ("result.json", "ledger.json", "impact.json", "meta.json", "trajectory.json")
MAX_OUTPUT_BYTES = 64_000_000  # per file; the sandbox output is untrusted
MAX_FLOW_CHOICES = 50

# Model settings the sandbox may see. Keys and base URLs are deliberately absent.
MODEL_ENV = (
    "AREVIEW_CHEAP_MODEL",
    "AREVIEW_FRONTIER_MODEL",
    "AREVIEW_FALLBACK_MODEL",
    "AREVIEW_VERIFY_MODEL",
    "AREVIEW_STRICT_TOOLS",
    "AREVIEW_SEND_EFFORT",
    "AREVIEW_PRICES",
)
# Host env the container runtime CLI itself needs (socket location, rootless podman).
RUNTIME_ENV = (
    "PATH",
    "HOME",
    "DOCKER_HOST",
    "DOCKER_CONFIG",
    "DOCKER_CONTEXT",
    "CONTAINER_HOST",
    "XDG_RUNTIME_DIR",
)


@dataclass
class SandboxConfig:
    """The `[sandbox]` table of areview.toml."""

    runtime: str = "docker"  # docker | podman
    image: str = "areview-review:latest"
    network: str = "areview-review"  # internal network; only the proxy is reachable
    proxy_url: str = "http://areview-proxy:8780/v1"  # as seen from inside the sandbox
    proxy_admin_url: str = "http://127.0.0.1:8781"  # as seen from the worker
    proxy_admin_secret: str | None = None  # set via proxy_admin_secret_env
    cpus: float = 2.0
    memory: str = "4g"
    pids_limit: int = 256
    timeout_s: float = 900.0
    user: str = "10001:10001"
    tmp_size: str = "512m"
    max_tokens: int = 2_000_000  # per-run proxy token budget (and --max-tokens)
    max_requests: int = 500
    max_body_bytes: int = 4_000_000
    preflight: bool = True  # egress check before every agent-mode run (D6)
    outside_url: str = "https://example.com"  # host the preflight must NOT reach
    host_probe: bool = True  # also require the worker host's own services to be unreachable

    def __post_init__(self) -> None:
        if self.runtime not in ("docker", "podman"):
            raise ValueError(f"[sandbox] runtime must be docker or podman, not {self.runtime!r}")
        if self.user.split(":")[0] in ("", "0", "root"):
            raise ValueError("[sandbox] user must be a non-root uid")

    def budget(self) -> TokenBudget:
        return TokenBudget(
            max_tokens=self.max_tokens,
            max_requests=self.max_requests,
            max_body_bytes=self.max_body_bytes,
            ttl_s=self.timeout_s + 60,
        )


class TokenIssuer(Protocol):
    def mint_token(self, run_id: str, budget: TokenBudget) -> str: ...
    def revoke(self, run_id: str) -> None: ...


class HttpTokenIssuer:
    """Mints and revokes per-run tokens through the proxy's admin listener."""

    def __init__(self, admin_url: str, admin_secret: str, client: httpx.Client | None = None):
        if not admin_secret:
            raise ValueError("proxy admin secret is not set (proxy_admin_secret_env)")
        self._client = client or httpx.Client(base_url=admin_url, timeout=10.0)
        self._headers = {"authorization": f"Bearer {admin_secret}"}

    def mint_token(self, run_id: str, budget: TokenBudget) -> str:
        body = {"run_id": run_id, **budget.__dict__}
        r = self._client.post("/tokens", json=body, headers=self._headers)
        r.raise_for_status()
        token = r.json()["token"]
        if not isinstance(token, str):
            raise ValueError("proxy returned a non-string token")
        return token

    def revoke(self, run_id: str) -> None:
        self._client.delete(f"/tokens/{run_id}", headers=self._headers).raise_for_status()


# --- output loading ------------------------------------------------------------


class OutputError(Exception):
    pass


def load_run(out_dir: Path) -> ReviewRun:
    """Rebuild a ReviewRun from the files `ReviewRun.save` wrote. Raises OutputError."""
    raw: dict[str, Any] = {}
    for name in OUTPUT_FILES:
        p = out_dir / name
        if not p.is_file() or p.is_symlink():
            raise OutputError(f"missing {name}")
        if p.stat().st_size > MAX_OUTPUT_BYTES:
            raise OutputError(f"{name} is over {MAX_OUTPUT_BYTES} bytes")
        try:
            raw[name] = json.loads(p.read_text())
        except (ValueError, UnicodeDecodeError) as e:
            raise OutputError(f"{name} is not valid JSON: {e}") from e
    try:
        result = _parse_result(raw["result.json"])
        ledger = [LedgerEntry.model_validate(e) for e in _list(raw["ledger.json"], "ledger")]
        impact = raw["impact.json"]
        if impact is not None and not isinstance(impact, dict):
            raise OutputError("impact.json must be an object or null")
        meta = raw["meta.json"]
        if not isinstance(meta, dict):
            raise OutputError("meta.json must be an object")
        usage = meta.get("usage") or {}
        context_files = meta.get("context_files") or []
        flags = [InjectionFlag(**f) for f in _list(meta.get("injection_flags") or [], "flags")]
        trajectory = _list(raw["trajectory.json"], "trajectory")
        selection = _flow_selection(meta.get("flow_selection") or [])
    except (ValidationError, TypeError, ValueError, KeyError) as e:
        raise OutputError(f"invalid output: {e}") from e
    if not isinstance(usage, dict) or not all(isinstance(f, str) for f in context_files):
        raise OutputError("meta.json has invalid usage or context_files")
    return ReviewRun(
        result=result,
        ledger=ledger,
        impact=impact,
        injection_flags=flags,
        usage=usage,
        trajectory_json=json.dumps(trajectory),
        context_files=list(context_files),
        flow_selection=selection,
    )


def _flow_selection(value: Any) -> list[FlowChoice]:
    """The sandbox's flow requests. The tester still checks each name against the flows
    the target branch approved; this only bounds their shape and number."""
    rows = _list(value, "flow_selection")
    if len(rows) > MAX_FLOW_CHOICES:
        raise OutputError(f"flow_selection has more than {MAX_FLOW_CHOICES} entries")
    out = []
    for row in rows:
        choice = FlowChoice(**row)
        if not all(isinstance(v, str) and len(v) <= 500 for v in (choice.name, choice.reason)):
            raise OutputError("flow_selection entries must be short strings")
        out.append(choice)
    return out


def _list(value: Any, what: str) -> list[Any]:
    if not isinstance(value, list):
        raise OutputError(f"{what} must be a list")
    return value


def _parse_result(data: Any) -> ReviewResult:
    if isinstance(data, dict) and data.get("status") == "review_incomplete":
        return Incomplete(IncompleteReason(data["reason"]), str(data.get("detail", "")))
    return Complete(BugReport.model_validate(data))


def finish(rc: int, out_dir: Path, stderr: str) -> ReviewRun:
    """Map a finished `areview review` process to a ReviewRun (D13)."""
    if rc not in (0, EXIT_INCOMPLETE):
        return _failed(f"review process exited {rc}: {_tail(stderr)}")
    try:
        run = load_run(out_dir)
    except OutputError as e:
        return _failed(f"review process exited {rc} but its output is unusable: {e}")
    if (rc == 0) != isinstance(run.result, Complete):
        return _failed(f"exit code {rc} disagrees with result {type(run.result).__name__}")
    return run


def _failed(detail: str, reason: IncompleteReason = IncompleteReason.BRANCH_FAILED) -> ReviewRun:
    log.warning("sandboxed review failed: %s", detail)
    return ReviewRun(Incomplete(reason, detail))


def _tail(text: str, n: int = 2000) -> str:
    return text[-n:].strip()


# --- shared request plumbing ---------------------------------------------------


def _prior_ledger(prior_posted: frozenset[str]) -> list[dict[str, Any]]:
    """`areview review --prior-ledger` takes a ledger and uses the POSTED finding IDs;
    the runner only has the IDs, so it writes minimal placeholder entries."""
    placeholder = Bug(
        changed_file="(prior)",
        changed_lines="1",
        bug_category=BugCategory.LOGIC_ERROR,
        summary="Previously posted finding",
        comment="Placeholder carrying a posted finding ID.",
        diff_fix_suggestion="```diff\n```",
    )
    return [
        LedgerEntry(
            finding_id=fid,
            head_sha="",
            source="prior",
            bug=placeholder,
            verdict=Verdict.CONFIRMED,
            disposition=Disposition.POSTED,
        ).model_dump(mode="json")
        for fid in sorted(prior_posted)
    ]


def _write_inputs(req: RunRequest, in_dir: Path) -> tuple[bool, bool]:
    has_prior, has_desc = bool(req.prior_posted), bool(req.pr_description)
    if has_prior:
        (in_dir / "prior.json").write_text(json.dumps(_prior_ledger(req.prior_posted)))
    if has_desc:
        (in_dir / "pr.txt").write_text(req.pr_description)
    if req.external_findings:
        rows = [
            {
                "source": f.source,
                "symbol": f.symbol,
                "evidence": f.evidence,
                "bug": f.bug.model_dump(mode="json"),
            }
            for f in req.external_findings
        ]
        (in_dir / "findings.json").write_text(json.dumps(rows))
    if req.wiki_snapshot is not None:
        shutil.copyfile(req.wiki_snapshot, in_dir / "wiki.json")
    if req.linked_tickets is not None:
        (in_dir / "tickets.txt").write_text(req.linked_tickets)
    for p in in_dir.iterdir():
        p.chmod(0o644)
    return has_prior, has_desc


def review_argv(
    req: RunRequest,
    repo: str,
    out: str,
    in_dir: str,
    has_prior: bool,
    has_desc: bool,
    max_tokens: int | None,
) -> list[str]:
    """Arguments after the `areview` executable."""
    argv = ["review", "--mode", req.mode, "--repo", repo, "--base", req.base, "--head", req.head]
    argv += ["--out", out, "--max-findings", str(req.max_findings)]
    if req.trusted_base is not None:
        argv += ["--trusted-base", req.trusted_base]
    if has_prior:
        argv += ["--prior-ledger", f"{in_dir}/prior.json"]
    if has_desc:
        argv += ["--pr-description", f"{in_dir}/pr.txt"]
    if req.analyze_effort is not None:
        argv += ["--analyze-effort", req.analyze_effort]
    if req.select_flows:
        argv.append("--select-flows")
    for profile in req.profiles:
        argv += ["--profile", profile]
    if req.external_findings:
        argv += ["--external-findings", f"{in_dir}/findings.json"]
    if req.wiki_snapshot is not None:
        argv += ["--wiki-snapshot", f"{in_dir}/wiki.json", "--wiki-repo", req.extra["repo"]]
    if req.linked_tickets is not None:
        argv += ["--linked-tickets", f"{in_dir}/tickets.txt"]
    if req.mode == "agent" and max_tokens is not None:
        argv += ["--max-tokens", str(max_tokens)]
    return argv


def _run_dirs(tmp: Path) -> tuple[Path, Path]:
    out, in_dir = tmp / "out", tmp / "in"
    out.mkdir()
    in_dir.mkdir()
    out.chmod(0o777)  # the container's non-root uid must write here; tmp itself is 0700
    in_dir.chmod(0o755)
    return out, in_dir


# --- runners -------------------------------------------------------------------

Preflight = Callable[[SandboxConfig], Any]  # returns an object with .ok and .detail


class ContainerRunner:
    def __init__(
        self,
        config: SandboxConfig,
        issuer: TokenIssuer | None = None,
        model_env: Mapping[str, str] | None = None,
        preflight: Preflight | None = None,
        host_env: Mapping[str, str] | None = None,
    ) -> None:
        self.config = config
        self.issuer = issuer
        source = os.environ if model_env is None else model_env
        self.model_env = {k: source[k] for k in MODEL_ENV if source.get(k)}
        self.host_env = os.environ if host_env is None else host_env
        if preflight is None:
            from areview.sandbox.egress import preflight as default_preflight

            preflight = default_preflight
        self.preflight = preflight

    def network_for(self, mode: str) -> str:
        return self.config.network if mode == "agent" else "none"

    def container_env(self, mode: str, token: str | None) -> dict[str, str]:
        """Variables passed into the container (by name, values via the CLI's env)."""
        env: dict[str, str] = {}  # HOME etc. are fixed in the image
        if mode == "agent":
            if token is None:
                raise ValueError("agent mode needs a proxy token")
            env |= {"AREVIEW_BASE_URL": self.config.proxy_url, "AREVIEW_API_KEY": token}
            env |= self.model_env
        return env

    def build_command(
        self,
        req: RunRequest,
        name: str,
        out: Path,
        in_dir: Path,
        env_names: list[str],
        has_prior: bool,
        has_desc: bool,
    ) -> list[str]:
        argv = self.container_command(req.checkout, req.mode, name, out, in_dir, env_names)
        argv += ["areview"]
        argv += review_argv(
            req, "/work", "/out", "/in", has_prior, has_desc, self.config.max_tokens
        )
        return argv

    def container_command(
        self, checkout: Path, mode: str, name: str, out: Path, in_dir: Path, env_names: list[str]
    ) -> list[str]:
        c = self.config
        for p in (checkout, out, in_dir):
            if "," in str(p) or "=" in str(p):
                raise ValueError(f"path not usable in a --mount spec: {p}")
        argv = [
            c.runtime,
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            self.network_for(mode),
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,noexec,nosuid,nodev,size={c.tmp_size}",
            "--mount",
            f"type=bind,source={checkout.resolve()},target=/work,readonly",
            "--mount",
            f"type=bind,source={out},target=/out",
            "--mount",
            f"type=bind,source={in_dir},target=/in,readonly",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--user",
            c.user,
            "--pids-limit",
            str(c.pids_limit),
            "--memory",
            c.memory,
            "--cpus",
            str(c.cpus),
            "--workdir",
            "/tmp",
        ]
        for k in env_names:
            argv += ["-e", k]  # value comes from the runtime CLI's env, not the argv
        return [*argv, c.image]

    def cli_env(self, container_env: Mapping[str, str]) -> dict[str, str]:
        """Env for the docker/podman CLI process: what it needs to reach the daemon,
        plus the container variables. Nothing else from the worker's environment."""
        env = {k: self.host_env[k] for k in RUNTIME_ENV if self.host_env.get(k)}
        env |= container_env
        return env

    def run(self, req: RunRequest) -> ReviewRun:
        run_id = uuid.uuid4().hex[:16]
        name = f"areview-{run_id}"
        token: str | None = None
        if req.mode == "agent":
            if self.config.preflight:
                pf = self.preflight(self.config)
                if not pf.ok:
                    return _failed(f"egress preflight failed; refusing to run: {pf.detail}")
            if self.issuer is None:
                return _failed("no proxy token issuer configured for agent mode")
            try:
                token = self.issuer.mint_token(run_id, self.config.budget())
            except Exception as e:  # noqa: BLE001 - any minting failure means no review
                return _failed(f"could not mint a proxy token: {type(e).__name__}: {e}")
        try:
            with tempfile.TemporaryDirectory(
                prefix="areview-run-", ignore_cleanup_errors=True
            ) as tmp:
                out, in_dir = _run_dirs(Path(tmp))
                has_prior, has_desc = _write_inputs(req, in_dir)
                cenv = self.container_env(req.mode, token)
                argv = self.build_command(req, name, out, in_dir, sorted(cenv), has_prior, has_desc)
                try:
                    proc = subprocess.run(
                        argv,
                        env=self.cli_env(cenv),
                        capture_output=True,
                        text=True,
                        timeout=self.config.timeout_s,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    self.kill(name)
                    return _failed(
                        f"sandbox exceeded {self.config.timeout_s}s and was killed",
                        IncompleteReason.TIMEOUT,
                    )
                except OSError as e:
                    return _failed(f"could not start {self.config.runtime}: {e}")
                return finish(proc.returncode, out, proc.stderr)
        except (OSError, ValueError) as e:
            return _failed(f"sandbox setup failed: {e}")
        finally:
            if token is not None and self.issuer is not None:
                try:
                    self.issuer.revoke(run_id)
                except Exception as e:  # noqa: BLE001 - token still expires by TTL
                    log.error("could not revoke proxy token for run %s: %s", run_id, e)

    def kill(self, name: str) -> None:
        try:
            subprocess.run(
                [self.config.runtime, "kill", name],
                env=self.cli_env({}),
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            log.error("could not kill container %s: %s", name, e)


# Credentials a dev subprocess still must not inherit (D6: GitHub tokens stay with the
# worker and poster; the upstream key belongs to the proxy).
_SECRET_MARKERS = ("GITHUB", "GH_", "AREVIEW_UPSTREAM", "AREVIEW_PROXY_ADMIN", "WEBHOOK")


class LocalRunner:
    """Same contract as ContainerRunner, as a host subprocess with no isolation.
    For development only: the subprocess uses the host's model endpoint and key."""

    def __init__(
        self, timeout_s: float = 900.0, max_tokens: int | None = None, python: str | None = None
    ) -> None:
        self.timeout_s = timeout_s
        self.max_tokens = max_tokens
        self.python = python or sys.executable

    def env(self, host_env: Mapping[str, str] | None = None) -> dict[str, str]:
        src = os.environ if host_env is None else host_env
        return {k: v for k, v in src.items() if not any(m in k.upper() for m in _SECRET_MARKERS)}

    def run(self, req: RunRequest) -> ReviewRun:
        try:
            with tempfile.TemporaryDirectory(
                prefix="areview-run-", ignore_cleanup_errors=True
            ) as tmp:
                out, in_dir = _run_dirs(Path(tmp))
                has_prior, has_desc = _write_inputs(req, in_dir)
                argv = [self.python, "-m", "areview.cli"] + review_argv(
                    req,
                    str(req.checkout),
                    str(out),
                    str(in_dir),
                    has_prior,
                    has_desc,
                    self.max_tokens,
                )
                try:
                    proc = subprocess.run(
                        argv,
                        env=self.env(),
                        capture_output=True,
                        text=True,
                        timeout=self.timeout_s,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    return _failed(
                        f"review exceeded {self.timeout_s}s and was killed",
                        IncompleteReason.TIMEOUT,
                    )
                return finish(proc.returncode, out, proc.stderr)
        except OSError as e:
            return _failed(f"local review setup failed: {e}")

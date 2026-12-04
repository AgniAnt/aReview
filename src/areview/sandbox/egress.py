"""Pre-flight egress check, run before every sandboxed review (spec D6).

Three probe containers start on the review network with the same image and isolation
flags as a review:
- the outside probe must FAIL to reach `outside_url` (e.g. https://example.com);
- the proxy probe must reach the model proxy's `/healthz`;
- the host probe must FAIL to reach a one-off listener the worker opens on its own
  host. A plain `--internal` Docker network still lets containers reach host services
  on the bridge address; creating it with gateway mode `isolated` closes that path.

Each probe is a few lines of Python in the image (no curl needed). It exits 0 when it
reached its target, 1 when it could not connect. Anything else (the runtime failed,
the image is missing, the probe hung) counts as a failed check: fail closed.

The host probe assumes the worker runs on the container host. With a remote daemon
it cannot observe that host, so keep the isolated gateway mode there too.
"""

from __future__ import annotations

import json
import secrets
import socket
import subprocess
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlsplit

from areview.sandbox.runner import SandboxConfig

PROBE = (
    "import sys, urllib.request, urllib.error\n"
    "try:\n"
    "    urllib.request.urlopen(sys.argv[1], timeout=float(sys.argv[2]))\n"
    "except urllib.error.HTTPError:\n"
    "    sys.exit(0)\n"
    "except Exception:\n"
    "    sys.exit(1)\n"
    "sys.exit(0)\n"
)
# Reads the container's own routing table to find the address a host bridge would hold
# (the first address of each attached subnet, plus any default gateway), then asks that
# address for the nonce served by the worker's listener.
HOST_PROBE = (
    "import socket, struct, sys\n"
    "port, nonce, timeout = int(sys.argv[1]), sys.argv[2].encode(), float(sys.argv[3])\n"
    "def ip(h):\n"
    "    return socket.inet_ntoa(struct.pack('<I', int(h, 16)))\n"
    "targets = set()\n"
    "for row in open('/proc/net/route').read().splitlines()[1:]:\n"
    "    f = row.split()\n"
    "    if f[2] != '00000000':\n"
    "        targets.add(ip(f[2]))\n"
    "    elif f[1] != '00000000':\n"
    "        base = struct.unpack('!I', socket.inet_aton(ip(f[1])))[0]\n"
    "        targets.add(socket.inet_ntoa(struct.pack('!I', base + 1)))\n"
    "if not targets:\n"
    "    sys.exit(2)\n"
    "for t in sorted(targets):\n"
    "    try:\n"
    "        with socket.create_connection((t, port), timeout=timeout) as s:\n"
    "            if s.recv(64) == nonce:\n"
    "                print('host reachable at ' + t, file=sys.stderr)\n"
    "                sys.exit(0)\n"
    "    except OSError:\n"
    "        pass\n"
    "sys.exit(1)\n"
)
REACHABLE, UNREACHABLE = 0, 1
PROBE_TIMEOUT_S = 5.0


@contextmanager
def host_listener() -> Iterator[tuple[int, str]]:
    """A short-lived listener on all host interfaces that only hands out a nonce."""
    nonce = secrets.token_hex(16)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("0.0.0.0", 0))
        server.listen(4)
        server.settimeout(0.2)
        done = threading.Event()

        def serve() -> None:
            while not done.is_set():
                with suppress(OSError):
                    conn, _ = server.accept()
                    with conn:
                        conn.sendall(nonce.encode())

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            yield server.getsockname()[1], nonce
        finally:
            done.set()
            thread.join(timeout=2)


@dataclass
class ProbeResult:
    url: str
    expect_reachable: bool
    returncode: int | None  # None: the probe container did not finish
    detail: str = ""

    @property
    def passed(self) -> bool:
        want = REACHABLE if self.expect_reachable else UNREACHABLE
        return self.returncode == want


@dataclass
class PreflightResult:
    ok: bool
    outside_blocked: bool
    proxy_reachable: bool
    detail: str
    probes: list[ProbeResult] = field(default_factory=list)
    host_blocked: bool = True

    def to_json(self) -> str:
        d = asdict(self)
        return json.dumps(d, indent=2)


def proxy_health_url(proxy_url: str) -> str:
    u = urlsplit(proxy_url)
    return f"{u.scheme}://{u.netloc}/healthz"


def probe_command(
    config: SandboxConfig, url: str, name: str, script: str = PROBE, extra: tuple[str, ...] = ()
) -> list[str]:
    return [
        config.runtime,
        "run",
        "--rm",
        "--name",
        name,
        "--network",
        config.network,
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--user",
        config.user,
        "--pids-limit",
        "64",
        "--memory",
        "256m",
        config.image,
        "python",
        "-c",
        script,
        url,
        *extra,
        str(PROBE_TIMEOUT_S),
    ]


Run = Callable[..., Any]


def _probe(
    config: SandboxConfig, url: str, argv: list[str], expect_reachable: bool, run: Run
) -> ProbeResult:
    try:
        proc = run(argv, capture_output=True, text=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        return ProbeResult(url, expect_reachable, None, "probe timed out")
    except OSError as e:
        return ProbeResult(url, expect_reachable, None, f"could not start {config.runtime}: {e}")
    detail = (proc.stderr or "").strip()[-500:]
    return ProbeResult(url, expect_reachable, int(proc.returncode), detail)


def preflight(config: SandboxConfig, run: Run | None = None) -> PreflightResult:
    run = subprocess.run if run is None else run
    tag = uuid.uuid4().hex[:8]

    def check(kind: str, url: str, expect_reachable: bool) -> ProbeResult:
        argv = probe_command(config, url, f"areview-preflight-{kind}-{tag}")
        return _probe(config, url, argv, expect_reachable, run)

    outside = check("out", config.outside_url, False)
    proxy = check("proxy", proxy_health_url(config.proxy_url), True)
    probes = [outside, proxy]
    problems = []
    if outside.returncode == REACHABLE:
        problems.append(f"outside host {outside.url} is reachable from network {config.network}")
    elif not outside.passed:
        problems.append(f"outside probe did not run cleanly (rc={outside.returncode})")
    if proxy.returncode == UNREACHABLE:
        problems.append(f"model proxy {proxy.url} is not reachable")
    elif not proxy.passed:
        problems.append(f"proxy probe did not run cleanly (rc={proxy.returncode})")
    host_blocked = True
    if config.host_probe:
        try:
            with host_listener() as (port, nonce):
                argv = probe_command(
                    config, str(port), f"areview-preflight-host-{tag}", HOST_PROBE, (nonce,)
                )
                host = _probe(config, "worker host", argv, False, run)
        except OSError as e:
            host = ProbeResult("worker host", False, None, f"could not open a host listener: {e}")
        probes.append(host)
        host_blocked = host.passed
        if host.returncode == REACHABLE:
            problems.append(
                f"the worker host is reachable from network {config.network}; create it with "
                "gateway mode isolated (docker/README.md)"
            )
        elif not host.passed:
            problems.append(f"host probe did not run cleanly (rc={host.returncode})")
    return PreflightResult(
        ok=not problems,
        outside_blocked=outside.passed,
        proxy_reachable=proxy.passed,
        detail="; ".join(problems) or "egress limited to the model proxy",
        probes=probes,
        host_blocked=host_blocked,
    )

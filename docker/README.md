# Review sandbox

Each review runs in a disposable container (plan §6.1, spec D6). The container:

- has a read-only root, a fresh tmpfs `/tmp`, the checkout read-only at `/work`, a
  per-run input dir read-only at `/in`, and a per-run output dir at `/out`;
- runs as uid 10001 with `--cap-drop ALL`, `no-new-privileges`, pid, memory, and CPU
  limits, and is killed after `timeout_s`;
- sits on an internal network whose only reachable host is the model proxy (agent
  mode), or on `--network none` (deterministic mode);
- gets the proxy URL and a short-lived per-run proxy token as `AREVIEW_BASE_URL` /
  `AREVIEW_API_KEY`, plus model names. It never sees the real model key or any
  GitHub credential.

The worker reads the result files back from `/out` and re-validates them. Any failure
(bad exit, timeout, missing or invalid output, failed egress preflight) becomes a
"review incomplete" result, never an empty review.

## 1. Build the image

From the repo root:

```sh
docker build -f docker/Dockerfile.review -t areview-review:latest .
```

The build context is the repo root. The Dockerfile's ignore file includes only the
project metadata and source needed to build the image.

## 2. Create the internal review network

```sh
docker network create --internal \
  -o com.docker.network.bridge.gateway_mode_ipv4=isolated areview-review
```

`--internal` gives the network no route out. It is not enough on its own: Docker still
assigns the host an address on an internal bridge, so containers could reach host
services listening there or on `0.0.0.0`. Gateway mode `isolated` removes that address
([Docker docs, gateway modes](https://docs.docker.com/engine/network/port-publishing/));
it needs a recent Docker Engine. The preflight checks for this path and fails closed.
The proxy is the only container attached both to this network and to one with outside
access.

For rootless Podman use `podman network create --internal areview-review` and
`runtime = "podman"` in the config. The Podman path has not been exercised in CI; run
`areview sandbox preflight` on the target host before trusting it.

## 3. Run the model proxy

The proxy holds the real key, forwards only `POST /v1/chat/completions` and
`POST /v1/embeddings`, and accepts only per-run tokens the worker mints through its
admin listener. Run it as a container on the default bridge (outside access, admin port
published on host loopback), then attach it to the review network:

```sh
docker run -d --name areview-proxy \
  -p 127.0.0.1:8781:8781 \
  -e AREVIEW_UPSTREAM_BASE_URL=https://api.example.com/v1 \
  -e AREVIEW_UPSTREAM_API_KEY \
  -e AREVIEW_PROXY_ADMIN_SECRET \
  areview-review:latest \
  areview sandbox proxy --host 0.0.0.0 --port 8780 --admin-host 0.0.0.0 --admin-port 8781
docker network connect areview-review areview-proxy   # reachable from review containers
```

- Model API listener: `http://areview-proxy:8780/v1` from inside the review network.
- Admin listener: `http://127.0.0.1:8781` from the worker host. Every admin call needs
  `Authorization: Bearer $AREVIEW_PROXY_ADMIN_SECRET`; review containers never get the
  secret. (Inside the proxy container the admin port is also bound on the review
  network, so the secret is what protects it; bind `--admin-host` to the bridge
  interface's address if you want it unreachable from there too.)
- Add allowed paths with `--allow "POST /v1/responses"` (repeatable; replaces the
  defaults).
- Each request is logged with its run ID, status, tokens, and running totals. Over the
  token or request budget, the proxy returns 429 and the review ends as
  `review incomplete`. Streaming requests are rejected (usage could not be metered).

The proxy keeps tokens in memory: restarting it revokes every outstanding token.

## 4. Configure the worker

`areview.toml`:

```toml
[sandbox]
runtime = "docker"                          # or "podman"
image = "areview-review:latest"
network = "areview-review"                  # agent mode; deterministic mode uses "none"
proxy_url = "http://areview-proxy:8780/v1"  # as seen from inside the sandbox
proxy_admin_url = "http://127.0.0.1:8781"   # as seen from the worker
proxy_admin_secret_env = "AREVIEW_PROXY_ADMIN_SECRET"
cpus = 2.0
memory = "4g"
pids_limit = 256
timeout_s = 900
user = "10001:10001"                        # must be non-root
# optional
tmp_size = "512m"
max_tokens = 2000000                        # per-run proxy budget (also --max-tokens)
max_requests = 500
max_body_bytes = 4000000
preflight = true                            # egress check before every agent run
outside_url = "https://example.com"         # the preflight must NOT reach this
host_probe = true                           # nor a listener on the worker host
```

Model names reach the sandbox from the worker's environment: `AREVIEW_CHEAP_MODEL`,
`AREVIEW_FRONTIER_MODEL`, and optionally `AREVIEW_FALLBACK_MODEL`,
`AREVIEW_STRICT_TOOLS`, `AREVIEW_SEND_EFFORT`, `AREVIEW_PRICES`. Nothing else from the
worker's environment is passed in.

The checkout must be a full clone (not a `git worktree`, whose `.git` file points
outside the mount) containing both SHAs, with no `,` or `=` in its path.
The GitHub worker makes a self-contained clone for each run.

For browser flows, also build `docker/Dockerfile.tester`
(`docker build -f docker/Dockerfile.tester -t areview-tester:latest .`) and set
`pids_limit = 1024`.

Enable the optional functional tester with `tester_image` and a private `artifacts_dir`
in `[github]`. The tester runs in a separate `--network none` container with loopback,
workspace scratch, the read-only checkout, and no model or GitHub token. Put any required
browser runtime and offline package cache in its image. Use the review image for the
standard-library fixture. [Fixture setup](../examples/flows/README.md)

For model-directed browser steps, set `[github].directed_flows = true` in agent mode
and configure the worker's model endpoint. The tester asks for decisions over stdio
and stays on `--network none`. The worker checks each request against its own copy
of the target-branch plan before calling the model. `tester-decisions.json` records
the choices and model usage in the job's private artifact directory.

## Prewarm tester dependencies

The tester installs offline. To give it the packages a trusted lockfile names, fill a
cache from a pinned mirror and bake it into a derived tester image:

```sh
areview tester prewarm --repo /path/to/clone --ref <sha on main> --trusted-branch main \
  --mirror https://mirror.example/simple --context /tmp/prewarm
docker build --network <one that reaches only the mirror> -t areview-tester:myrepo /tmp/prewarm
```

Then set `[github].tester_image = "areview-tester:myrepo"`. Rebuild when the lockfile on
the target branch changes.

- Only a commit already on `--trusted-branch` is accepted, and only its `package.json`,
  `package-lock.json` or `npm-shrinkwrap.json`, `pyproject.toml`, and `uv.lock` are
  read. No repository code enters the build context.
- Every lockfile URL must be on the mirror or an `--allow-host`, with a sha256 or
  stronger hash. npm lockfiles may also name `registry.npmjs.org`, which npm rewrites to
  the mirror. uv fetches lockfile URLs as written, so lock against the mirror
  (`uv lock --default-index <mirror>`).
- Git, path, URL, and workspace dependencies, source-only Python packages, and mirrors
  that need credentials are refused or unsupported.
- npm runs with `--ignore-scripts` and uv with `--no-build`.
- These checks cannot see where a mirror redirects. Restrict the build host's network to
  the mirror; the command does not do that for you.
- npm lockfiles need Node and npm in the base image. The shipped images do not have them.
- The tester's `/tmp` is mounted `noexec`, so compiled extensions and native binaries
  installed there do not load. Pure-Python and pure-JavaScript dependencies do. Large
  caches may need a bigger `[sandbox].tmp_size`.
- Start the app through the installed environment, for example
  `command = ".venv/bin/python app/server.py"`.

Use `--cache-dir DIR` instead of `--context` to fill a directory for a host-side tester
(`AREVIEW_PACKAGE_CACHE=DIR`), or neither to only check the lockfiles.

## 5. Check and run

```sh
areview sandbox preflight            # exit 0 only if example.com is unreachable and the proxy is
areview sandbox run --repo /path/to/clone --base <sha> --head <sha> --mode agent
areview sandbox run --local ...      # same contract as a host subprocess, no isolation (dev)
```

The preflight starts three probe containers on the review network: one must fail to
reach `outside_url`, one must reach the proxy's `/healthz`, and one must fail to reach
a temporary listener on the worker host. Anything else, including a probe that could
not run, fails closed, and the worker refuses to run agent-mode reviews.

## 6. End-to-end container check

`python docker/integration/check.py` builds the images, creates throwaway networks,
and drives signed webhooks through the receiver, worker, sandbox, proxy, and poster
against a fake GitHub and a fake model service. It needs Docker and outbound access to
`outside_url` for its positive control, and no production secrets. Run it on the Linux
host that will run the worker (the host probe is only meaningful there). The CI workflow runs it on every pull request. It also covers model-assisted flow
selection and a tester image prewarmed from a loopback mirror.
[CI workflow](../.github/workflows/ci.yml)

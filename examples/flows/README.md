# Functional flow fixture

This example is a small HTTP app with sign-in and checkout flows. The fixture uses
Python's standard library. The flows write logs and request traces, including an
assertion for each step.

Put the example files in a Git repository and commit the initial revision. Keep
`.areview/flows.toml` and the flow scripts in the base revision. From a development
checkout, run the tester against that revision and a second commit.

```sh
uv run areview tester run --repo /path/to/fixture --base BASE --head HEAD --out runs/fixture
```

The tester exports both commits to scratch space and reads the configuration and
flow scripts from the base revision. The command prints a JSON report. An
incomplete run exits 1 and reports what interrupted it. The report lists artifact
paths for each attempt.

Run the CLI directly with repositories and commands you trust. For PRs, use the
GitHub worker's separate, network-isolated tester container. Its image needs Git
and the runtimes used by the app and the flows. A custom browser flow also needs
its browser and driver baked into that image. Configure browser request and write
logs under `ARTIFACT_DIR` so the runner can stop on reported scope violations.

Both flows here are marked `model_selectable`, so with
`[github].flow_selection = "model"` the selector may ask for them when a change outside
their path globs, such as a helper that sign-in imports, could affect the journey. It can
only name flows; the steps stay the reviewed scripts on the base branch.

When the app needs dependencies, populate the matching package cache in the
tester image with [`areview tester prewarm`](../../docker/README.md#prewarm-tester-dependencies). The `install` command supports `npm ci` with `package-lock.json` or
`npm-shrinkwrap.json`, or `uv sync --frozen` or `uv sync --locked` with `uv.lock`.
The tester runs each installer offline.

## Browser variant

The same two skills also run through the pages in `app/web.py` with headless Chromium.
Each attempt records a video, a screenshot per step, a Playwright trace, and a step log.

```sh
uv sync --extra browser && uv run playwright install chromium
uv run --extra browser python examples/flows/verify_browser.py --out runs/browser
```

The script makes three clean runs and three planted functional regressions (sign-in,
checkout total, and a checkout button that only the UI exercises), writes
`summary.json`, and exits 1 if an expectation fails. To use the browser flows in your
own copy, put `flows.browser.toml` at `.areview/flows.toml` on the base branch. Inside
the worker, set `[github].tester_image` to the image from `docker/Dockerfile.tester`.

## Model-directed browser steps

`flows.browser.toml` links each journey to a reviewed plan under `flows/directed/`.
The base plan defines selectors, fixture values, assertions, and which steps can
run next. The worker sends only the plan's listed observation values and step IDs
to the model. The resulting base sequence is replayed on head to compare the apps
under the same actions. The runner retains screenshots, traces, video, and step logs.

```sh
uv run --extra browser python examples/flows/verify_browser.py --directed --out runs/browser-directed
```

The local verifier uses a scripted step chooser and runs three clean cases and
three planted regressions. A hosted worker can enable this path with
`[github].directed_flows = true`, `mode = "agent"`, and a browser tester image.

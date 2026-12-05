# aReview

AI-assisted code review that posts only bug findings, each backed by evidence. The design is in [`docs/ai-code-review.md`](docs/ai-code-review.md) and the build order in [`docs/implementation-plan.md`](docs/implementation-plan.md).

The reviewer runs locally or as a GitHub App. The worker supports containerized reviews, a findings ledger, author feedback, functional regression tests, a per-repository wiki, and advisory risk checks. The experiment CLI evaluates model, effort, and context changes against a labelled dataset.

What has been verified, with measured results and the criteria still blocked on people or live access, is in [`docs/verification-report.md`](docs/verification-report.md).

## Setup

```sh
uv sync
uv run pytest -q
```

## GitHub App shadow mode

Create a GitHub App with **Contents** read, **Pull requests** read/write, and **Checks** write. Subscribe to `pull_request`, `pull_request_review`, `pull_request_review_comment`, `issue_comment`, and `push`. Point the webhook to `/webhook` on the receiver and set a webhook secret. Install the app on the repositories selected for shadow review.

```toml
[github]
app_id = "123456"
private_key_path = "/run/secrets/areview-app.pem"
webhook_secret_env = "AREVIEW_WEBHOOK_SECRET"
db_path = "var/areview.db"
cache_dir = "var/cache"
shadow = true
mode = "deterministic"
flow_selection = "paths"   # or "analysis" / "model", see "Choosing flows"
directed_flows = false     # optional model-directed browser steps in agent mode
profiles = []              # agent mode only, see "Review profiles"

[risk]
advisory = true

[feedback]
filter_enabled = false

[wiki]
enabled = false
tickets = false
```

The worker requests every installation token down-scoped, with contents read only. For GitHub Enterprise Server, set `[github].api_url` and `clone_url`.

Build the review image and create the isolated network using the sandbox instructions. Then start the receiver and worker with the same configuration and database. Use `mode = "agent"` after configuring the model proxy. The worker processes review, approval, and feedback jobs. It also processes default-branch refreshes when the wiki is enabled. Linked tickets use GitHub Issues read permission.

```sh
uv run areview github --config areview.toml serve
uv run areview github --config areview.toml worker
uv run areview feedback metrics --db var/areview.db --html > review-metrics.html
```

Keep inline posting and risk enforcement in shadow/advisory mode until the shadow findings and historical risk decisions have been reviewed (see [Rollout gates](#rollout-gates)). Enable the feedback filter and wiki separately after evaluating their effects on precision. Stability is measured by repeated eval runs. Merge and canonical Git revert events feed the weekly metrics from webhooks. Incidents can be recorded with `areview risk event`.

Set `[github].artifacts_dir` to a private directory to retain trajectories and tester evidence. Setting `tester_image` in the same table enables the separate offline tester. Its image needs the app's runtime and cached locked dependencies. The fixture runs with Python and Git. [Sandbox setup](docker/README.md) · [Functional flow fixture](examples/flows/README.md)

### Choosing flows

With a `tester_image` set, `[github].flow_selection` decides which verification flows run.

| Value | Order | Flows that run |
|---|---|---|
| `paths` (default) | tester, then review | Those whose path globs match a changed file |
| `analysis` | review, then tester | Those, plus flows named by what change impact or Analyze observed (flow name, trigger word, or file path) |
| `model` (agent mode) | review, then tester | Those, plus flows a cheap model asks for from the approved list |

A flow is on the approved list only if the **target branch** marks it `model_selectable = true`, it is a functional flow with a `skill` document, and its category is `auth-regression`, `checkout-regression`, or `logic-error`. The selector has no tools and can only return names from that list. It cannot write steps or commands, name an address, remove a path-selected flow, or start a scanner. The tester checks each name against the base flow map again. A failed or refused selection leaves the review incomplete.

The selector reads each approved flow's skill document, so keep real credentials out of those files. Measure a mode on a trusted dataset with `areview eval --tester --flow-selection analysis`; no real model has driven the selector yet.

### Model-directed browser steps

Set `[github].directed_flows = true` in agent mode with a browser tester image and a model endpoint configured on the worker. A flow can use this mode when its target-branch definition names a reviewed browser plan. The worker's model chooses the next permitted step on the base app from a closed list. The isolated tester repeats that order on the head app and checks the same assertions. The worker retains its decisions and usage in `tester-decisions.json`. [Example plans and verification command](examples/flows/README.md#model-directed-browser-steps)

### Review profiles

Profiles add specialised, defensive Analyze passes: `access-control`, `data-integrity`, `error-handling`, and `caller-compatibility`. Each is limited to its own bug categories and its candidates go through the same verifier. They cost extra model calls, are off by default, and have not been measured. Enable them with `--profile NAME`, `[github].profiles`, or an experiment variant, and run `experiments refusal-smoke` with the profiles you enable.

## Commands

```sh
# Change-impact analysis only (spec §3): changed symbols, callers, contract changes
uv run areview impact --repo PATH --base BASE --head HEAD

# Review with no model (deterministic baseline): contract mismatches and removed-but-called functions
uv run areview review --repo PATH --base BASE --head HEAD --out runs/pr-123

# Review with models (Find Context -> Analyze -> Verify -> Submit)
uv run areview review --mode agent --repo PATH --base BASE --head HEAD \
    --pr-description pr.txt --prior-ledger runs/pr-123/ledger.json --out runs/pr-123-r2

# Agent mode with a specialised pass, recording which approved flows the model asks for
uv run areview review --mode agent --profile access-control --select-flows \
    --repo PATH --base BASE --head HEAD --out runs/pr-123

# Check a merged commit's lockfiles against a pinned mirror, then write a tester image
# build context that holds a prewarmed cache (see docker/README.md)
uv run areview tester prewarm --repo PATH --ref SHA --trusted-branch main \
    --mirror https://mirror.example/simple --context runs/prewarm

# Eval: synthetic seeds, then score a reviewer (3 runs per PR, test split by default)
uv run areview dataset make-seeds --out eval/seeds
uv run areview eval --dataset eval/seeds --split all --runs 3 --out runs/eval-baseline
uv run areview eval --dataset eval/seeds --split all --mode agent --out runs/eval-agent

```

## Building the eval set from real repos

Harvested records are unlabelled and do not count until a person confirms a label. Records (`eval/reverts/`, `eval/szz/`) are regenerated by harvesting and are gitignored; labels (`eval/labels/`) are the durable work and are committed.

```sh
# 1. Harvest. Mature repos revert; young repos fix forward, so use SZZ on those.
uv run areview dataset harvest-reverts --repo eval/corpus/django_django --out eval/reverts
uv run areview dataset harvest-fixes  --repo eval/corpus-trending/NandhaKishorM_laya --out eval/szz

# 2. Propose labels with a model (resumable; fetches linked GitHub issues with gh)
uv run areview dataset label --records eval/szz --out eval/labels/laya.<model>.jsonl

# 3. Check the labeller against human labels before trusting it at scale
uv run areview dataset agreement --a eval/labels/session-prelabels.jsonl --b eval/labels/reverts.<model>.jsonl

# 4. A person confirms or rejects each proposal (a/r/u/s/q)
uv run areview dataset confirm --labels eval/labels/laya.<model>.jsonl --records eval/szz

# 5. Merge confirmed labels and evaluate
uv run areview dataset apply-labels --records eval/szz --labels eval/labels/laya.<model>.jsonl --out eval/labelled/laya.jsonl
uv run areview eval --dataset eval/labelled --split all
```

Label verdicts: `bug` (with locations and category), `not_bug` (reverted or fixed for another reason; becomes a known-clean case), `unsure` (excluded until resolved).

`review` prints the `bugs` JSON (spec §4) and exits 0. If any decision-critical step fails, is refused, or hits the budget, it prints `{"status": "review_incomplete", ...}` and exits 3. It never reports a failed run as `{"bugs": []}`.

With `--out`, a run writes `result.json`, `ledger.json` (every candidate with its verdict and disposition), `impact.json`, `trajectory.json`, and `meta.json` (usage, cache hit rate, context files, injection flags).

## Model configuration (agent mode)

Agent mode calls any OpenAI-compatible Chat Completions endpoint.

| Variable | Meaning |
|----------|---------|
| `AREVIEW_BASE_URL` | Endpoint, e.g. `https://host/v1` (falls back to `OPENAI_BASE_URL`) |
| `AREVIEW_API_KEY` | API key (falls back to `OPENAI_API_KEY`) |
| `AREVIEW_CHEAP_MODEL` | Model for context selection (required) |
| `AREVIEW_FRONTIER_MODEL` | Model for analysis and verification (required) |
| `AREVIEW_FALLBACK_MODEL` | Optional frontier fallback, tried once after a refusal |
| `AREVIEW_STRICT_TOOLS` | `0` if the endpoint rejects `strict` function schemas |
| `AREVIEW_SEND_EFFORT` | `0` if the endpoint rejects `reasoning_effort` |
| `AREVIEW_PRICES` | Optional `{"model": [input, output, cached_input]}` in $/1M tokens; enables `--max-usd` |

Each review has a token cap (`--max-tokens`, default 2M). Hitting the cap yields "review incomplete".

## Wiki and experiments

- `areview wiki crawl --help` shows how to index a checkout. `wiki enqueue-crawl` queues a full refresh. `wiki batch-submit` and `wiki batch-apply` support model summaries through an OpenAI-compatible Batch endpoint. The GitHub worker supplies bounded per-PR wiki and ticket inputs to the review container. For a trusted local checkout, use `review --mode agent --wiki-config areview.toml --wiki-repo OWNER/REPO` to include the configured read-only MCP tools.
- `areview experiments compare --help` covers wiki-on/off runs, verifier-model inversion, and verifier panels. `experiments sweep` measures reasoning effort. `experiments nightly --dry-run` previews eligible backlog issues. Use `--batch-submit MODEL` followed by `--batch-id ID --dry-run` to preview the findings a Batch verifier confirmed.

## Rollout gates

None of these change configuration; each reports whether there is enough evidence.

```sh
# Shadow precision (before posting inline comments). A person fills in "outcome".
uv run areview feedback shadow-sample --db var/areview.db --repo OWNER/REPO > sample.jsonl
uv run areview feedback shadow-label  --db var/areview.db --repo OWNER/REPO --file sample.jsonl --labeler YOUR-NAME
uv run areview feedback shadow-report --db var/areview.db --repo OWNER/REPO --bar 0.8

# Comment filter (before filter_enabled = true): precision on a later period
uv run areview feedback holdout --db var/areview.db --repo OWNER/REPO --human-only

# Risk bands (before advisory = false): replay history for code owners to review
uv run areview risk history --records eval/reverts --repo eval/corpus/django_django --out runs/risk-history

# Wiki (before enabled = true) and model experiments
cat eval/variants/README.md
```

## Verification

```sh
uv run pytest -q
python docker/integration/check.py --out runs/integration        # Linux host with Docker
python docker/integration/check.py --local --out runs/local      # wiring only, no containers
uv run --extra browser python examples/flows/verify_browser.py --out runs/browser
uv run python examples/flows/make_eval_records.py --out eval/seeds-flows
uv run areview eval --dataset eval/seeds-flows/dataset.jsonl --split all --tester
```

CI is defined in [`ci/github-actions.yml`](ci/github-actions.yml). It is not active until moved to `.github/workflows/`; the file's header has the command.

## Project rules

Put a `review.md` at the repo root (or under `.github/` or `docs/`). It is read from the PR's **target branch**, also on incremental rounds, so a PR cannot change the rules it is reviewed under. `areview review --trusted-base REF` names that branch when `--base` is something else. A section that names path globs loads only when a matching file changes:

```markdown
## Payments <!-- paths: payments/**, billing/*.py -->
Amounts are integer cents. Rounding anywhere else is a bug.
```

## Layout

```
src/areview/
  schema/      bugs JSON contract, ReviewResult (Complete | Incomplete), ledger records
  impact/      git access, diff parsing, ast changes, call graph, contracts, binding checker
  context/     read-only agent tools, untrusted-input wrapping, review.md loading
  llm/         provider-neutral interface + OpenAI-compatible client (budget, refusals)
  agent/       prompts, stages, orchestration, deterministic rendering
  evaluation/  dataset records, seeds, revert harvesting, harness and keep/revert rule
  github/      webhook receiver, checkout, review worker and poster
  sandbox/     container runners, model proxy and egress checks
  feedback/    outcomes, metrics and comment filtering
  tester/      base/head functional regression runner and dependency prewarm
  wiki/        indexed context, tickets and MCP adapters
  risk/        change scoring, approval rules and audit records
  experiments/ model and effort comparisons, backlog verification
docker/        review and tester images, sandbox setup, end-to-end container check
examples/flows example app with sign-in and checkout verification skills
eval/          label proposals (unconfirmed) and experiment variants
```

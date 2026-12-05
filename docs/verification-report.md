# Verification report

Run on 2026-12-04 and 2026-12-05. Test, container, browser, and baseline results below were re-run on 2026-12-05 at code commit `327a55f`; the corpus measurements (Phases 1, 2 real records, 8) are from the first pass. Companion to the [implementation plan](implementation-plan.md): what each exit criterion has behind it, what was measured, and what is still blocked.

Three things were not available, and nothing below stands in for them:

- **No model endpoint.** No agent-mode result in this repository measures model quality. Model, Batch, and experiment paths ran against a scripted HTTP service (`tests/fake_services.py`).
- **No GitHub App installation.** No webhook, check run, or comment has gone to real GitHub.
- **No person-confirmed labels.** All 154 label rows under `eval/labels*/` have status `proposed`.

## Phase status

| Phase | Built | Exit criteria met | Still open |
|---|---|---|---|
| 0 Foundations | yes | Schema round-trip tests pass | CI has not run on GitHub; §2.1 defaults need sign-off |
| 1 Change impact | yes | §4.1 example produces the failing caller; the binding checker answers `unknown` rather than `fails` when unsure; under 2 s on repositories of up to 250 Python files | The team has not set the speed target (see [Phase 1 timing](#phase-1-timing)) |
| 2 Eval harness | yes | Deterministic baseline scored | 0 of the 50 real records are audited |
| 3 Review agent | yes | Fault injection: a failed branch is `Incomplete`, never `{"bugs": []}`, including profile and flow-selection failures | Agent beating the baseline needs a model and audited records; precision bar (Q15) |
| 4 GitHub, sandbox, ledger | yes | Webhook-to-comment round trip, forced failure, egress, and injection checks pass against fake services in real containers | Shadow precision on real PRs: needs an installation and human labels |
| 5 Feedback | yes | Metrics and holdout commands work | No live repo; no outcome labels, so no precision change is measured; filter stays off |
| 6 Tester | yes | Planted auth and checkout regressions caught with artifacts; clean changes produce no findings across 3 runs, on the example app | See [Phase 6 limits](#phase-6-limits) |
| 7 Wiki and context | yes | Default is off, which is what an unrecorded A/B requires | The A/B result itself needs a model |
| 8 Risk | yes | No hard-block path missed on 408 historical commits | Code owners have not reviewed the band distribution; the check stays advisory |
| 9 Experiments | partly | Comparison, sweep, panel, inversion, nightly, and refusal tooling run end to end on the scripted service; optional specialised profiles (Q14) built | No A/B result; TokenEconomizer trial not run; DAST not enabled |

## Test runs

| Check | Result |
|---|---|
| Tests, macOS arm64, `browser` and `mcp` extras | 517 passed |
| Tests, Ubuntu 24.04 arm64 VM at `327a55f` | 432 passed, 3 skipped (browser test; two npm prewarm tests, no npm in the VM) |
| `ruff format --check`, `ruff check`, `mypy --strict`, `uv lock --check` | clean |

## Phase 4: containers, shadow mode, and egress

`python docker/integration/check.py` on an Ubuntu 24.04 arm64 virtual machine with Docker 29.5.2: **46 checks passed, 0 failed** with model-directed browser testing enabled for the fixture. The earlier `--local` run, without containers, had 16 passing checks. Signed webhooks went through the real receiver, worker, git checkout, sandbox, model proxy, preflight, and poster. GitHub and the model service were doubles.

| Area | Checked |
|---|---|
| Egress | Preflight passes on an isolated internal network; fails on a plain `--internal` one (host reachable) and on a bridge network (outside reachable) |
| Isolation | uid 10001, no capabilities, no new privileges, read-only apart from `/tmp` and `/out`; only the proxy port reachable; `network none` reaches nothing |
| Proxy | Other paths refused (403), unknown token (401), admin call without secret (401); the upstream saw only the upstream key |
| Shadow | Neutral check runs only; no review or comment; badly signed webhook rejected |
| Failure | Model error and failed preflight both produce a neutral "review incomplete" check |
| Posting (fake only) | One `COMMENT` review with an inline comment; both comment IDs stored after confirmation |
| Privilege | No token requested with contents write; nothing approved; no content, ref, or merge endpoint called |
| Injection | Phrase in the PR body flagged, wrapped as untrusted, and followed by no privileged action |
| Tester containers | HTTP and browser regressions reported with retained evidence; 3 clean changes each with no findings; scratch directories removed |
| Flow selection | A broken helper outside every flow's path globs: path selection ran nothing; with the selector (scripted) the approved flows ran and the sign-in regression was reported. The selector request offered only its closed-list submission |
| Directed browser steps | The worker used the scripted model to choose approved steps, retained the decision record, and replayed the base order on head. It caught the UI checkout regression. Three clean runs produced no findings, and an out-of-list choice left the review incomplete |
| Prewarm | A tester image built its cache from a loopback mirror; with `--network none` it installed and caught a regression. The same pull request on the unwarmed image was reported incomplete |

Defects found and fixed by this work:

1. **Host services were reachable from review containers.** The documented `docker network create --internal` leaves the host's bridge address reachable. The network now uses gateway mode `isolated`, and the preflight refuses to run when a listener on the worker host can be reached. The negative control above shows the old setup failing it.
2. The tester image did not start Playwright on arm64 (`libatomic1` missing).
3. Installation tokens for the poster were requested with every permission the App holds. They are now down-scoped, with contents read.
4. A flow retry reused the dirty application server, so a one-off failure could be reported as a regression.
5. File names, the impact summary, and some tool results reached prompts outside the untrusted wrapper.
6. A method moved into a base class was reported as removed but still called (two false positives on one pytest record).
7. On incremental rounds `review.md` was read from the previous reviewed head, which the pull request controls. It is now read from the target-branch commit.
8. A flow that regressed without any changed file under its path globs produced no finding and the run looked clean. The finding is now attached to a changed line, labelled as not a diagnosis, and a run that cannot attach it is incomplete.

Not covered: amd64, rootless Podman, IPv6-enabled networks, a worker talking to a remote Docker daemon (the host probe cannot see that host).

## Phase 6: browser verification

`examples/flows/verify_browser.py` on macOS (headless Chromium, Playwright 1.65.3):

| Run | Result |
|---|---|
| Clean change, 3 runs | Both flows passed each time, 3.4 to 4.0 s per run |
| Planted: sign-in rejects the right password | `auth-regression` on `app/auth.py` |
| Planted: checkout total is wrong | `checkout-regression` on `app/checkout.py` |
| Planted: checkout button calls a missing route (UI only) | `checkout-regression` on `app/web.py` |

Each attempt wrote a video, a screenshot per step, a Playwright trace, a step log, and a request log. The script writes them with `summary.json` under `--out`.

### Flow selection

`[github].flow_selection` can review first and then add flows from observed behaviour (`analysis`) or ask a cheap model to pick from the flows the target branch marked `model_selectable` (`model`). The default stays `paths`.

What the tests show, with a scripted model: the selector is given no tools; its names are a closed list read from the base commit, so a pull request cannot add to it or rewrite the steps it reads; unlisted names are dropped by the review and again by the tester; it cannot remove a path-selected flow; a refusal or malformed answer leaves the review incomplete. It ran over HTTP with the real `openai` SDK against the scripted service, and through the real worker and containers. **Nothing here measures whether a real model picks well, or whether either mode improves recall.** `areview eval --tester --flow-selection` measures that once there is a model and trusted records.

Costs of turning it on: Analyze no longer sees tester findings, because it runs first; the risk check is published without test evidence and then updated.

### Model-directed browser steps

`[github].directed_flows` lets a model choose among permitted next steps from a reviewed plan on the base app. The tester replays that order on the head app. Reviewed assertions and retained artifacts establish a regression. The worker holds the model and checks requests against the target-branch plan. The container uses `--network none`, with decisions exchanged over stdio.

The tests cover steps outside the permit list, invalid observations, replay divergence, and failure handling. The browser fixture exercises multiple valid step orders and retains the decision log alongside the browser evidence. The model service in the container test is scripted.

### Phase 6 limits

- Directed browser testing is opt-in and depends on a reviewed plan. Model quality and cost on a live endpoint remain unmeasured.
- In the default `paths` mode, observed behaviour does not select flows.
- A finding from a flow chosen by behaviour or by the model may sit on a line that is not the cause.
- Evidence is the example app only. No real application has been driven.
- New lockfile names are held as `security` candidates for the analyst. npm, uv, Poetry, and requirements files are read; other ecosystems are not.

### Dependency prewarm

`areview tester prewarm` fills a package cache from a pinned mirror using only the manifest and lockfile of a merged commit; the tester installs from a private copy of it, offline.

- Exercised: real `npm` and `uv` against a loopback mirror serving one hand-built package, mirror shut down, install from the cache alone; and the uv path in containers.
- Not exercised: a real or authenticated mirror, a large dependency tree, npm inside a container (the shipped images have no Node).
- The tester's `/tmp` is `noexec`, so compiled extensions installed there are refused by the loader (checked directly in the review image). Only pure-Python and pure-JavaScript dependencies work. Allowing execution there would loosen isolation; that is an owner decision and was not made.
- The command checks what the lockfile asks for. It does not restrict the network of the host that runs it, and cannot see mirror redirects.
- Whether an operator prewarm meets Q29, which assumed a mirror as the tester's one egress host, needs security sign-off.

## Phase 2: measured baselines

The deterministic reviewer (no model). Reproduce with the commands in the README.

| Dataset | Records | Known bugs | Runs | Recall | Precision | False positives | Incomplete |
|---|---|---|---|---|---|---|---|
| Synthetic seeds | 22 | 16 | 3 | 25.0% (95% interval 5.9–47.1%) | 100% | 0 | 0/66 |
| Example-app regressions, with `--tester` | 3 | 2 | 3 | 100% | 100% | 0 | 0/9 |
| laya, SZZ records, **model-proposed labels** | 37 | 85 | 1 | 0.0% | n/a (nothing reported) | 0 | 0/37 |
| Revert records, **model-proposed labels** | 43 | 46 | 1 | 0.0% | 0 of 1 | 1 | 0/43 |

Synthetic and example-app numbers are for developing the pipeline, never headline results. The two real datasets use unconfirmed labels from one model (a GPT subagent), so they are not audited results either.

The one finding on the revert records that matches no label (`django_django/revert/72f769f49482`) is a required parameter added to `display_for_field` while a test the commit did not touch still calls it with two arguments. Reading the source, it looks like a real break that the proposed label misses. No label was changed; a person should decide. Before the inheritance fix the same run reported three unmatched findings.

### Label provenance and agreement

| File | Rows | Labeller |
|---|---|---|
| `eval/labels-sol/laya.sol-subagent.jsonl` | 40 (33 bug, 4 not bug, 3 unsure) | GPT subagent |
| `eval/labels-sol/reverts.sol-subagent.jsonl` | 47 (35, 8, 4) | GPT subagent |
| `eval/labels/laya.deepseek-flash.jsonl` | 13, partial run | DeepSeek Flash |
| `eval/labels/reverts.deepseek-flash.jsonl` | 7, partial run | DeepSeek Flash |
| `eval/labels/session-prelabels.jsonl` | 47 (27, 9, 11) | Claude Opus session |

| Pair | Shared | Same verdict | Overlapping location, both "bug" |
|---|---|---|---|
| Opus pre-labels vs GPT (reverts) | 47 | 72% | 81% of 26 |
| Opus pre-labels vs Flash (reverts) | 7 | 86% | 100% of 4 |
| GPT vs Flash (reverts) | 7 | 100% | 80% of 5 |
| GPT vs Flash (laya) | 13 | 85% | 100% of 11 |

This is agreement between models, not accuracy. `areview dataset confirm` is how a person turns proposals into labels.

### Corpus revisions

Harvested records are not committed. Regenerate them from clones at these commits.

| Repository | Commit |
|---|---|
| Textualize/rich | `3a109ccdffe5` |
| django/django | `936ffb0bbeae` |
| encode/httpx | `e347fb5e93b9` |
| fastapi/fastapi | `8e36534d99c0` |
| pallets/click | `08b803cf32ce` |
| pallets/flask | `49943b5a9441` |
| psf/black | `ed4f31b842ab` |
| psf/requests | `76dfda3dbbe3` |
| pypa/pip | `0d0a297457c2` |
| pytest-dev/pytest | `f0b067d1921a` |
| python-attrs/attrs | `024bf0140284` |
| python-poetry/poetry | `3cc663a73852` |
| NandhaKishorM/laya | `a105ae3e7206` |

## Phase 5: comment filter

`areview feedback holdout` replays the filter on a later period, learning only from before it. There are no outcome labels from any live repository, so on real data the verdict is `insufficient data: 0/20 labels`. Its behaviour is covered by tests on constructed histories, which are not evidence about precision. **No precision change is claimed, and the filter is off.**

Before turning it on, also consider that any human commenter, not only the PR author, can currently label a finding through a reply or a thumbs-down.

## Phase 7: wiki on and off

`areview experiments prepare-wiki` builds one wiki per record from its base commit. On the 37 laya records it built 68,989 entries in about a minute without a model; no history was attached, because no label is confirmed. The A/B (`experiments compare`) ran end to end on the synthetic records with the scripted service, where the wiki tools were called and their output stayed wrapped. **There is no recall or precision result. The wiki stays off.**

## Phase 8: historical risk replay

`areview risk history` over 11 repositories with harvested reverts (fastapi has none), weights `2026-12-v1`, no test evidence. Controls are other non-merge commits from the same date range and size limit.

| Group | Commits | Low | Medium | High | Hard-blocked | Median score |
|---|---|---|---|---|---|---|
| Later reverted | 205 | 104 | 99 | 2 | 27 | 23.1 |
| Control | 203 | 136 | 66 | 1 | 18 | 18.2 |

- Medium or High: 49% of reverted commits against 33% of controls.
- Score separation (AUC): **0.652**, 95% interval 0.596–0.705. The score carries some signal and is far from a gate on its own.
- Hard-block paths missed: **0**. This compares the gate against git's own list of changed paths using the configured globs. It shows the pipeline loses no matching path, not that the globs are complete.
- Hard-block areas hit: auth 21, migrations 25, CI workflows 3. No payments, secrets, permissions, or public API path appears in these libraries.
- Limits: 172 of the 408 commits are from Django; a revert is not always a defect; a control may have been fixed forward.

For code owners: these sensitive-looking files fall in no area. Add any that should always need a human under `[risk.hard_blocks]`.

- `django/core/signing.py`, `django/utils/crypto.py`
- `django/middleware/csrf.py`, `django/views/csrf.py`
- `django/core/management/commands/migrate.py`, `django/core/checks/migrations.py`
- `requests/sessions.py`
- `poetry/utils/authenticator.py`
- `blib2to3/pgen2/tokenize.py` (a false match on "token")

### Phase 1 timing

`run_impact` timed one commit at a time on the first harvested reverts of each repository (Apple silicon laptop). Batched blob reads produced the same definitions, call sites, unresolved counts, and candidates.

| Repository | Python files | Commits | Median before | Median after | Max after |
|---|---|---|---|---|---|
| psf/requests | 35 | 5 | 0.65 s | 0.23 s | 0.36 s |
| pallets/click | 91 | 4 | 0.70 s | 0.30 s | 0.39 s |
| pytest-dev/pytest | 203 | 5 | 1.79 s | 0.71 s | 0.84 s |
| pypa/pip | 250 | 5 | 4.61 s | 1.47 s | 1.81 s |
| django/django | 2831 | 3 | 26.79 s | 7.46 s | 8.61 s |

A full risk assessment over the 408 commits of the replay, 8 in parallel, took a median 3.1 s (p95 11.3 s, max 13.5 s). Django is far above "a few seconds"; caching the base call graph per commit is the obvious next step.

## Phase 9: what was exercised

| Item | State |
|---|---|
| Model inversion, verifier panel, effort sweep | Run on the scripted service; commands in [`eval/variants`](../eval/variants/README.md) |
| Nightly backlog sweep with Batch | Submit and collect tested over HTTP with the real `openai` SDK; no real Batch job |
| Wiki Batch summaries | Same |
| Refusal smoke test (Q20) | `experiments refusal-smoke` passes and fails correctly on the scripted service; not run on a real model |
| Specialised reviewers (Q14) | Four defensive profiles (`access-control`, `data-integrity`, `error-handling`, `caller-compatibility`), off by default, each limited to its categories and verified like Analyze. Tested with a scripted model only: **no recall, precision, cost, or refusal result** |
| DAST (Q9) | The tester has an optional report-reading hook, commented out in the example. No scanner, workflow, or scan was added or run |
| TokenEconomizer trial (Q10) | Not run. It needs a week of use on real repositories; `feedback metrics` reports cost per review per week, which would be the readout |

## CI

`ci/github-actions.yml` has three jobs: tests with lint and types, browser verification, and the container check. **It has never run.** GitHub refused the push of a file under `.github/workflows/` because the available token lacks the `workflow` scope. The file passes `actionlint`. To enable it:

```sh
gh auth refresh -h github.com -s workflow
mkdir -p .github/workflows && git mv ci/github-actions.yml .github/workflows/ci.yml
# remove the header comment, then commit and push
```

## What needs a person or live access

1. Enable CI (above).
2. Confirm or replace the §2.1 defaults, including data retention (Q28).
3. Confirm labels with `areview dataset confirm` until about 50 real records are audited (Q11).
4. Configure a model endpoint, then run the agent eval, `refusal-smoke`, the wiki A/B, the profile A/B, the flow-selection modes, and the other experiments.
5. Create and install the GitHub App on one or two repositories in shadow mode.
6. Label shadow findings (`feedback shadow-sample`, `shadow-label`) and set the precision bar for `shadow-report`.
7. After real outcomes accumulate, run `feedback holdout --human-only`.
8. Have code owners review the risk replay and the uncovered paths before making the check required.
9. Decide which flows to mark `model_selectable`, confirm the prewarm approach against Q29 with security, and run it against the real mirror.
10. Run the one-week TokenEconomizer trial (Q10), if it is still wanted.

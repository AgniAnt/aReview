# Common brief for phase-build agents

You are one of several agents building phases 4–9 of aReview **in parallel, in the same checkout** (the repository root). Read this whole file first, then your phase section in `docs/implementation-plan.md` and the spec sections it cites in `docs/ai-code-review.md`.

## Project

Python 3.12, managed with `uv`. Run everything with `uv run ...`. The system reviews pull requests and posts only bug findings, each with evidence. Phases 0–3 (core) are done and must not be changed by you.

## Ownership rules (strict)

- Create and edit **only** the files listed as yours in your task. Other agents are editing other packages right now.
- **Do not edit** shared files: `src/areview/cli.py`, `store.py`, `runner.py`, `config.py`, `github/client.py`, `github/fake.py`, anything in `schema/`, `agent/`, `context/`, `llm/`, `impact/`, `evaluation/`, `pyproject.toml`, `uv.lock`, `README.md`, anything in `docs/` except your own brief notes, `tests/fakes.py`, `tests/conftest.py`, and other agents' packages and tests.
- If you need a change in a shared file, **do not make it**. Write it up in your final reply (exact change and why). The lead integrates it.
- Do not add dependencies. Available: stdlib, `pydantic`, `httpx`, `fastapi`, `uvicorn`, `pyjwt[crypto]`, `openai`, `unidiff`, and the optional `mcp` extra (already installed). Tests: `pytest`, `pytest-asyncio`.
- Do not touch `eval/` (long-running background jobs write there). No git commits, no branch changes.
- Tests must run offline: no network, no real GitHub, no Docker (not installed), no real model calls.

## Code map (read these before writing)

| Module | What it gives you |
|---|---|
| `areview.agent.review` | `review(repo, base, head, ReviewOptions, llm) -> ReviewRun`. `ReviewOptions` has extension points: `extra_tools: list[ToolSpec]`, `extra_context: list[(title, untrusted_text)]`, `external_findings: list[ExternalFinding]` (pre-verified findings with evidence, e.g. from the tester), `analyze_effort`, `prior_posted` (finding IDs already posted; D11), `pr_description`, `max_findings`. `ReviewRun` has `result` (`Complete(report)` or `Incomplete(reason, detail)`), `ledger: list[LedgerEntry]`, `usage`, `save(dir)`. |
| `areview.runner` | `RunRequest`, `ReviewRunner` protocol (`run(req) -> ReviewRun`), `InProcessRunner`. |
| `areview.store` | `Store(path)`: SQLite with `jobs` (`enqueue` supersedes older queued jobs of the same kind for a PR, `claim(kinds)`, `finish`), `deliveries` (`seen_delivery`), `reviews` (`record_review`, `reviews_for`), `findings` ledger (`record_finding` with GitHub `comment_id` + `node_id`, `findings_for`, `posted_finding_ids`, `finding_by_comment`, `update_finding(addressed_at=, outcome=, outcome_source=, ...)`). Add your own tables with `store.ensure([DDL])`; prefix table names with your package name. Raw access: `store.query`, `store.execute`, `store.tx()`. |
| `areview.github.client` | `GitHub` protocol (get_pull, create_review (COMMENT only, never APPROVE), create_issue_comment, create_check_run, list_reviews, list_review_comments, comment_reactions, create_issue, compare), `ReviewComment`, `PostedComment`, `AppAuth` (app JWT -> installation token), `HttpGitHub`. |
| `areview.github.fake` | `FakeGitHub`, an in-memory double that records writes. Use it in tests. |
| `areview.config` | `load(path)` reads `areview.toml`; `section(cfg, "<table>", YourDataclass)` builds your dataclass from your table; keys ending `_env` read an environment variable (secrets never live in the file). |
| `areview.schema.bugs` | `Bug` (the six fixed keys), `BugReport`, `BugCategory` (includes `auth-regression`, `checkout-regression`, `known-incident-pattern`, `logic-error`), `parse_line_range`, `ranges_overlap`. |
| `areview.schema.ledger` | `LedgerEntry`, `Verdict`, `Disposition`, `Outcome` (fixed, wrong, intentional, doesnt_matter), `finding_id(file, symbol, category)`. |
| `areview.schema.result` | `Complete`, `Incomplete`, `IncompleteReason`. |
| `areview.impact.*` | `Repo` (read-only git: `git`, `show`, `diff`, `grep`, `ls_files`, `resolve`), `parse_diff` -> `FileChange` (`head_lines`, `base_lines`, `removed_lines`), `run_impact(repo, base, head)` -> `ImpactReport` (`changed_paths()`, `graph.definitions`, `graph.in_degree(name)`, `graph.callers_of`, `graph.transitive_callers`, `changes.changed_symbols`). |
| `areview.llm.base` | `LLM` protocol (`run_tool_loop(stage, system, user, tools, terminal) -> dict`), `ToolSpec`, `StageConfig`, `Tier`, `strict_object`, `LLMError` subclasses. `areview.llm.openai_compat` has `LLMConfig.from_env()` and `OpenAICompatLLM` (OpenAI-compatible endpoint; the project does not use the Anthropic SDK). |
| `areview.context.untrusted` | `wrap(source, text)` for any repo/PR/ticket/wiki text going into a prompt (D5); `scan` for injection phrases. |
| `tests/fakes.py` | `ScriptedLLM` (per-stage scripted terminal outputs) and `tool(tools, name)`. |
| `tests/conftest.py` | `make_repo(base_files, head_files) -> (Repo, base_sha, head_sha)` builds a throwaway git repo; `seed_records` fixture. To create repos yourself in tests, set env `HOME` to a temp dir and give git author/committer env vars (see `tests/test_harvest.py`) so the developer's global git config (commit signing) is not used. |

## CLI

Expose subcommands from `src/areview/<your package>/cli.py` with a function `register(subparsers)` that adds **one** top-level command named after your package (e.g. `areview github ...`, `areview risk ...`) with its own subcommands. `areview.cli` already imports these modules if they exist.

## Quality bar

- `uv run mypy` clean (strict), `uv run ruff check src tests` clean, and run `uv run ruff format` **only on your own files**.
- Tests for every behaviour the plan's exit criteria name, offline and deterministic. Name test files `tests/test_<package>_*.py`.
- Run your tests with `uv run pytest -q tests/test_<package>_*.py`. Then run the full suite once at the end. Failures in other agents' in-progress files are not yours: report them, don't fix them.
- Follow the spec's safety rules: untrusted text wrapped (D5), failures surface as "review incomplete" never `{"bugs": []}` (D13), no automatic fixes or approvals (D14, D2), credentials never enter the sandboxed pipeline (D6).
- Keep code direct. No speculative abstractions, no half-finished features. Where something truly needs live infrastructure (a GitHub App, Docker), implement it fully behind an interface, test it with fakes, and say exactly what's needed to run it live.

## Final reply (keep it tight)

1. Files created.
2. What is implemented, mapped to the plan's exit criteria; anything deliberately left out and why.
3. Shared-file changes you need the lead to make (exact).
4. What is needed to run it live.
5. Test, mypy, and ruff results (paste the summary lines).

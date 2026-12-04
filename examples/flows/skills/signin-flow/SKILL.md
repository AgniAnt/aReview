---
name: signin-flow
description: Verify that sign-in still works on a PR's head. Drives the login and session steps against the app on localhost, asserts state after each step, and records a log, a request trace and (for browser flows) video. Use when auth code changes or Analyze bugs suspects a sign-in regression.
---

# signin-flow

A verification skill (spec D10). aReview runs it on the base branch first, then on
head; only a pass on base and a failure on head becomes an `auth-regression` finding.

## Scope

You should only access `$BASE_URL`. Do not contact any other host. Write only under
`$ARTIFACT_DIR`. The scope monitor ends the run on any other host or write.

## Inputs

| Variable | Meaning |
|---|---|
| `BASE_URL` | The app under test, always `http://127.0.0.1:<port>` |
| `ARTIFACT_DIR` | Where every artifact goes |
| `AREVIEW_SCOPE` | The scope statement above, as text |

## Steps and assertions

1. **Reject wrong password**: `POST /login` with a wrong password. Assert 401.
2. **Sign in**: `POST /login` as `alice`. Assert 200 and a non-empty `token`.
3. **Session identifies the user**: `GET /me` with the token. Assert 200 and `user == "alice"`.
4. **Anonymous access is refused**: `GET /me` with no token. Assert 401.

Stop at the first failed assertion and name that step.

## Recording

- `signin-flow.log`: one line per step, request and assertion.
- `trace.json`: every request, response (passwords redacted) and assertion, per step.
- `requests.jsonl`: one line per request (`{"method", "url"}`), read by the scope monitor.
- `result.json`: `{"passed": bool, "failed_step": "<step>: expected <assertion>"}`.
- Browser variant (UI steps: wrong password shows "Sign-in failed", the right one
  reaches the shop, a cleared session returns to sign-in): `video/*.webm`, one
  screenshot per step, `trace.zip`, `steps.json`, and `requests.jsonl` from the
  browser's request events. Other origins are logged and aborted.

## Spokes

- HTTP script: [`flows/signin_flow.py`](../../flows/signin_flow.py)
- Browser script: [`flows/browser/signin_browser.py`](../../flows/browser/signin_browser.py),
  selected by [`flows.browser.toml`](../../flows.browser.toml)
- Recorders: [`flows/flowlib.py`](../../flows/flowlib.py),
  [`flows/browser/browserlib.py`](../../flows/browser/browserlib.py)

## Gotchas

- A failure with no artifact is never reported (D3). Write the log before each request,
  not only at the end, so a crash still leaves evidence.
- Sessions are in memory: each attempt, retries included, starts from a fresh server,
  so never rely on state from an earlier run.
- Do not seed test users from the PR's code; credentials come from base fixtures.

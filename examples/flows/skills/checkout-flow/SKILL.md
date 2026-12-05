---
name: checkout-flow
description: Verify that a signed-in user can still fill a cart and check out on a PR's head. Asserts the cart contents, order total and status after each step and records a log, a request trace and (for browser flows) video. Use when checkout, cart or pricing code changes or Analyze bugs suspects a checkout regression.
---

# checkout-flow

A verification skill (spec D10). aReview runs it on the base branch first, then on
head; only a pass on base and a failure on head becomes a `checkout-regression` finding.

## Scope

You should only access `$BASE_URL`. Do not contact any other host, including payment
providers: the app under test must use its local test double. Write only under
`$ARTIFACT_DIR`.

## Inputs

`BASE_URL`, `ARTIFACT_DIR`, `AREVIEW_SCOPE` (see `signin-flow`).

## Steps and assertions

1. **Sign in** as `alice`. Assert 200 and a token.
2. **Add items**: `POST /cart` tea x2, then mug x1. Assert the cart is `{"tea": 2, "mug": 1}`.
3. **Check out**: `POST /checkout`. Assert 200, `total_cents == 2100`, `status == "paid"`.
4. **Cart is empty afterwards**: a second `POST /checkout` returns 400.

Stop at the first failed assertion and name that step.

## Recording

Same files as `signin-flow`: `checkout-flow.log`, `trace.json`, `requests.jsonl`,
`result.json`; the browser variant writes video, per-step screenshots, `steps.json`,
and `trace.zip` instead of `trace.json`.

## Spokes

- HTTP script: [`flows/checkout_flow.py`](../../flows/checkout_flow.py)
- Browser script: [`flows/browser/checkout_browser.py`](../../flows/browser/checkout_browser.py),
  selected by [`flows.browser.toml`](../../flows.browser.toml)
- Recorders: [`flows/flowlib.py`](../../flows/flowlib.py),
  [`flows/browser/browserlib.py`](../../flows/browser/browserlib.py)

## Gotchas

- Totals are integer cents; compare exactly, never with floats.
- A flow that reaches a real payment host is a scope violation, not a pass.
- Prices live in base fixtures; a PR changing prices on purpose will fail this flow,
  so the finding names the step and the reviewer decides.

"""checkout-flow in a real browser (skills/checkout-flow/SKILL.md, browser variant)."""

from __future__ import annotations

import sys

from browserlib import BrowserRecorder, run
from signin_browser import sign_in


def steps(r: BrowserRecorder) -> None:
    r.begin("sign in")
    r.page.goto("/")
    sign_in(r, "wonderland")
    r.text("#who", "Signed in as alice")

    r.begin("add items to the cart")
    for name, cart in [("Add tea", "tea x1"), ("Add tea", "tea x2"), ("Add mug", "tea x2, mug x1")]:
        r.page.get_by_role("button", name=name).click()
        r.text("#cart", cart)

    r.begin("check out")
    r.page.get_by_role("button", name="Check out").click()
    r.text("#order", "Order paid: 2100 cents")

    r.begin("cart is empty after checkout")
    r.text("#cart", "empty")
    r.page.get_by_role("button", name="Check out").click()
    r.text("#order", "Checkout failed")


if __name__ == "__main__":
    sys.exit(run("checkout-flow", steps))

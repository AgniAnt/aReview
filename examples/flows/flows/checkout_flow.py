"""checkout-flow: the verification skill in skills/checkout-flow/SKILL.md, as a script."""

from __future__ import annotations

import sys

from flowlib import Recorder, run


def steps(r: Recorder) -> None:
    r.begin("sign in")
    status, body = r.request("POST", "/login", {"username": "alice", "password": "wonderland"})
    r.check(status == 200 and bool(body.get("token")), "sign-in succeeds")
    token = str(body["token"])

    r.begin("add items to the cart")
    status, body = r.request("POST", "/cart", {"sku": "tea", "qty": 2}, token=token)
    r.check(status == 200, "POST /cart tea x2 returns 200")
    status, body = r.request("POST", "/cart", {"sku": "mug", "qty": 1}, token=token)
    r.check(body.get("cart") == {"tea": 2, "mug": 1}, "cart holds tea x2 and mug x1")

    r.begin("check out")
    status, body = r.request("POST", "/checkout", token=token)
    order = body.get("order") or {}
    r.check(status == 200, "POST /checkout returns 200")
    r.check(order.get("total_cents") == 2 * 450 + 1200, "order total is 2100 cents")
    r.check(order.get("status") == "paid", "order status is paid")

    r.begin("cart is empty after checkout")
    status, _ = r.request("POST", "/checkout", token=token)
    r.check(status == 400, "a second checkout is refused")


if __name__ == "__main__":
    sys.exit(run("checkout-flow", steps))

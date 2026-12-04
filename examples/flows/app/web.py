"""The browser pages of the example app: sign-in, cart, and checkout."""

from __future__ import annotations

_PAGE = """<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Example shop</title><link rel="icon" href="data:,"></head>
<body>
{body}
<script>
{script}
</script>
</body>
</html>
"""

SIGN_IN = _PAGE.format(
    body="""<h1>Sign in</h1>
<form id="signin">
  <label>Username <input name="username" autocomplete="username"></label>
  <label>Password <input name="password" type="password" autocomplete="current-password"></label>
  <button type="submit">Sign in</button>
</form>
<p id="status" role="status"></p>""",
    script="""
document.getElementById("signin").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  const response = await fetch("/login", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({username: form.get("username"), password: form.get("password")}),
  });
  if (!response.ok) {
    document.getElementById("status").textContent = "Sign-in failed";
    return;
  }
  sessionStorage.setItem("token", (await response.json()).token);
  location.assign("/shop");
});
""",
)

SHOP = _PAGE.format(
    body="""<h1>Shop</h1>
<p id="who"></p>
<button type="button" data-sku="tea">Add tea</button>
<button type="button" data-sku="mug">Add mug</button>
<p>Cart: <span id="cart">empty</span></p>
<button type="button" id="checkout">Check out</button>
<p id="order" role="status"></p>""",
    script="""
const token = sessionStorage.getItem("token");
const headers = {"Content-Type": "application/json", "Authorization": "Bearer " + token};
const show = (id, text) => { document.getElementById(id).textContent = text; };

fetch("/me", {headers}).then(async (response) => {
  if (!response.ok) { location.assign("/"); return; }
  show("who", "Signed in as " + (await response.json()).user);
});

for (const button of document.querySelectorAll("button[data-sku]")) {
  button.addEventListener("click", async () => {
    const body = JSON.stringify({sku: button.dataset.sku, qty: 1});
    const response = await fetch("/cart", {method: "POST", headers, body});
    if (!response.ok) { show("cart", "error"); return; }
    const cart = (await response.json()).cart;
    show("cart", Object.entries(cart).map(([sku, qty]) => sku + " x" + qty).join(", "));
  });
}

document.getElementById("checkout").addEventListener("click", async () => {
  const response = await fetch("/checkout", {method: "POST", headers});
  if (!response.ok) { show("order", "Checkout failed"); return; }
  const order = (await response.json()).order;
  show("order", "Order " + order.status + ": " + order.total_cents + " cents");
  show("cart", "empty");
});
""",
)

PAGES = {"/": SIGN_IN, "/shop": SHOP}

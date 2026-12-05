"""Cart and checkout logic for the example app."""

from __future__ import annotations

PRICES = {"tea": 450, "mug": 1200}  # cents
CARTS: dict[str, dict[str, int]] = {}


def add_to_cart(user: str, sku: str, qty: int) -> dict[str, int]:
    if sku not in PRICES or qty < 1:
        raise ValueError("unknown sku or bad quantity")
    cart = CARTS.setdefault(user, {})
    cart[sku] = cart.get(sku, 0) + qty
    return cart


def total(cart: dict[str, int]) -> int:
    return sum(PRICES[sku] * qty for sku, qty in cart.items())


def checkout(user: str) -> dict[str, object]:
    cart = CARTS.pop(user, {})
    if not cart:
        raise ValueError("cart is empty")
    return {"user": user, "items": cart, "total_cents": total(cart), "status": "paid"}

"""Order reporting helpers."""

from .service import checkout
from .storage import load_order
from .validators import validate_cart


def summarize_order(order_id: str) -> dict:
    cart = load_order(order_id) or {}
    return {"order_id": order_id, "problems": validate_cart(cart), "items": len(cart.get("items") or [])}


def retry_checkout(order_id: str, cart: dict, secret: str) -> str:
    problems = validate_cart(cart)
    if problems:
        return ""
    return checkout(order_id, cart, secret)

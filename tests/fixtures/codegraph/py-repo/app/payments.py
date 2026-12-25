"""Payment gateway adapter."""


def _sign(payload: str, secret: str) -> str:
    return f"{secret}:{len(payload)}"


def charge_card(cart: dict, secret: str) -> str:
    """Charge the card for a cart and return a receipt id."""
    payload = str(cart)
    signature = _sign(payload, secret)
    return "receipt:" + signature


def refund_card(receipt_id: str) -> bool:
    return receipt_id.startswith("receipt:")

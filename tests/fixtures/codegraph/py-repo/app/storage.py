"""Order persistence."""

ORDERS: dict = {}


def save_order(order_id: str, cart: dict) -> str:
    ORDERS[order_id] = cart
    return order_id


def load_order(order_id: str) -> dict | None:
    return ORDERS.get(order_id)


def delete_order(order_id: str) -> bool:
    return ORDERS.pop(order_id, None) is not None

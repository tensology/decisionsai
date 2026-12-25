"""Order service: validate, charge, persist."""

from .payments import charge_card, refund_card
from .storage import save_order
from .validators import assert_valid_cart, validate_cart


class OrderService:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    def place_order(self, order_id: str, cart: dict) -> str:
        assert_valid_cart(cart)
        receipt = charge_card(cart, self.secret)
        save_order(order_id, cart)
        return receipt

    def cancel_order(self, order_id: str, receipt: str) -> bool:
        refund_card(receipt)
        from .storage import delete_order

        return delete_order(order_id)


def checkout(order_id: str, cart: dict, secret: str) -> str:
    service = OrderService(secret)
    return service.place_order(order_id, cart)

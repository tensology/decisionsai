"""Cart validation."""


class ValidationError(Exception):
    """Raised when a cart is invalid."""


def validate_cart(cart: dict) -> list[str]:
    """Return validation problems for a cart."""
    problems: list[str] = []
    if not cart.get("items"):
        problems.append("empty cart")
    if cart.get("total", 0) < 0:
        problems.append("negative total")
    return problems


def assert_valid_cart(cart: dict) -> None:
    if validate_cart(cart):
        raise ValidationError("invalid cart")

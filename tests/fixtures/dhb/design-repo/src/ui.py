"""UI helpers for the design fixture repo."""


def render_button(label: str, variant: str = "primary") -> str:
    return f"<button class='btn btn-{variant}'>{label}</button>"


def apply_theme(tokens: dict) -> dict:
    return {"background": tokens.get("bg", "#0d1642"), "accent": tokens.get("accent", "#f97316")}

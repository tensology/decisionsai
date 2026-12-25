"""Layout helpers."""

from .ui import render_button


def render_card(title: str, body: str) -> str:
    return f"<section class='card'><h2>{title}</h2><p>{body}</p>{render_button('Open')}</section>"


def page_shell(content: str) -> str:
    return f"<main class='wrap'>{content}</main>"

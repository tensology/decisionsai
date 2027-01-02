"""Reliable clipboard intake for chat and voice turns.

Main-chat ``process_chat_input`` previously never injected clipboard text, so a
pasted protocol could vanish. The voice path injected at most 4000 characters,
which silently truncated long protocols. This helper injects on every surface
and, when the clipboard is large, writes the full text to a temp file and tells
the model to read that file instead of guessing from a truncated excerpt.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from distr.core.agent.services.llm.tool_routing import (
    get_clipboard_content_fast,
    should_inject_clipboard,
)

logger = logging.getLogger(__name__)

CLIPBOARD_INLINE_LIMIT = 12000
CLIPBOARD_EXCERPT_LIMIT = 1500
_CLIPBOARD_MARKER = "[Clipboard content:"
_CLIPBOARD_FILE_MARKER = "[Clipboard file:"


def persist_clipboard_snapshot(text: str, *, directory: str | None = None) -> str:
    """Write clipboard text to a temp file and return the absolute path."""
    folder = Path(directory) if directory else Path(tempfile.gettempdir()) / "decisions-clipboard"
    folder.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        suffix=".txt",
        prefix="clipboard-",
        dir=str(folder),
        delete=False,
    )
    try:
        handle.write(text)
        handle.flush()
        return handle.name
    finally:
        handle.close()


def format_clipboard_block(clipboard_text: str, *, persist_dir: str | None = None) -> str:
    """Return the context block to append for this clipboard payload."""
    text = str(clipboard_text or "").strip()
    if not text:
        return ""
    if len(text) <= CLIPBOARD_INLINE_LIMIT:
        return f"{_CLIPBOARD_MARKER}\n{text}]"
    path = persist_clipboard_snapshot(text, directory=persist_dir)
    excerpt = text[:CLIPBOARD_EXCERPT_LIMIT]
    return (
        f"{_CLIPBOARD_FILE_MARKER} {path}]\n"
        f"{_CLIPBOARD_MARKER}\n{excerpt}\n"
        f"...[clipboard truncated in prompt; full {len(text)} characters are in {path}. "
        f"Read that file with execute_code or file_operations before creating events.]"
    )


def inject_clipboard_into_turn(
    user_text: str,
    user_content: str,
    *,
    clipboard_text: str | None = None,
    persist_dir: str | None = None,
) -> str:
    """Append clipboard context when the user is pointing at the clipboard."""
    content = str(user_content or "")
    if _CLIPBOARD_MARKER in content or _CLIPBOARD_FILE_MARKER in content:
        return content
    if not should_inject_clipboard(user_text):
        return content
    payload = clipboard_text
    if payload is None:
        try:
            payload = get_clipboard_content_fast()
        except Exception:
            logger.debug("clipboard read failed", exc_info=True)
            payload = None
    block = format_clipboard_block(payload or "", persist_dir=persist_dir)
    if not block:
        return content
    return f"{content.rstrip()}\n\n{block}"

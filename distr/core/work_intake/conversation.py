"""Conversation context for work intake.

Telegram and voice turns used to reach the classifier with an empty
``conversation_context``. Pronoun follow-ups then stopped at ``ask_missing_info``,
and a later ``Do it`` never saw the original request. This module loads recent
thread text and remembers the last unanswered intake ask for that channel.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from distr.core.work_intake.contracts import WorkIntake

logger = logging.getLogger(__name__)

_PENDING: dict[str, str] = {}
_SHORT_CONFIRM_RE = re.compile(
    r"(?:do\s+it|go\s+ahead|go\s+for\s+it|send\s+it|proceed|yes(?:\s+please)?|"
    r"yep|yeah|sure|ok(?:ay)?|sounds?\s+good|looks?\s+good)[.!?]*",
    re.I,
)


def pending_key(intake: WorkIntake) -> str:
    """Stable key for one channel thread."""
    source = getattr(intake.source, "value", intake.source)
    thread = str(intake.source_thread_id or "").strip()
    user = str(intake.source_user_id or "").strip()
    if not thread and not user:
        return ""
    return "|".join((str(source or ""), thread, user))


def is_short_confirmation(text: str) -> bool:
    """True for a bare confirmation such as ``Do it``."""
    return bool(_SHORT_CONFIRM_RE.fullmatch(str(text or "").strip()))


def remember_pending_request(intake: WorkIntake, request_text: str) -> None:
    """Keep the unanswered work request so the next confirmation can resume it."""
    body = " ".join(str(request_text or "").split())
    key = pending_key(intake)
    if not body or not key:
        return
    _PENDING[key] = body[:4000]


def clear_pending_request(intake: WorkIntake) -> None:
    """Drop a remembered request after it is routed or abandoned."""
    _PENDING.pop(pending_key(intake), None)


def pending_request(intake: WorkIntake) -> str:
    """Return the last unanswered request for this channel thread."""
    key = pending_key(intake)
    if not key:
        return ""
    return str(_PENDING.get(key) or "")


def history_context_for_chat(chat_id: Any, *, limit: int = 8) -> str:
    """Return recent user/assistant lines for a Decisions chat thread."""
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return ""
    if cid <= 0:
        return ""
    try:
        from distr.core.chat import ChatService

        rows = ChatService.get_chat_history(cid) or []
    except Exception:
        logger.debug("work intake: chat history lookup failed", exc_info=True)
        return ""
    lines: list[str] = []
    for row in rows[-max(1, int(limit)) :]:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "").strip() or "user"
        content = " ".join(str(row.get("content") or "").split())
        if content:
            lines.append(f"{role}: {content[:500]}")
    return "\n".join(lines)


def attach_conversation_context(
    intake: WorkIntake,
    *,
    chat_id: Any = None,
    extra: str = "",
) -> WorkIntake:
    """Fill ``conversation_context`` from chat history, pending asks, and extras."""
    parts = [
        str(intake.conversation_context or "").strip(),
        str(extra or "").strip(),
        pending_request(intake),
        history_context_for_chat(chat_id or intake.source_thread_id or (intake.metadata or {}).get("chat_id")),
    ]
    merged = "\n".join(part for part in parts if part)
    intake.conversation_context = merged[:4000]
    return intake


def resume_text_for_confirmation(intake: WorkIntake) -> str:
    """If this turn is a bare confirmation, return the pending work request."""
    if not is_short_confirmation(intake.text):
        return ""
    pending = pending_request(intake)
    if pending:
        return pending
    context = str(intake.conversation_context or "").strip()
    return context

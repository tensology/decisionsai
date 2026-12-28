"""Channel-prioritized thread context across Telegram, Remote App, and Desktop.

DecisionsAI shares one unified agent conversation across mediums so the agent
always retains cross-channel awareness, while prioritizing the *active* medium's
own recent thread so a burst of Desktop voice chat cannot drown out an ongoing
Telegram or Remote App thread (and vice versa).
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

MARKER = "[Channel thread context]"
END_MARKER = "[/Channel thread context]"

_CHANNEL_LABELS = {
    "telegram": "Telegram",
    "remote": "Remote App",
    "base_jump_live": "Basejump Live",
    "desktop": "Desktop",
}


def normalize_channel(source_platform: Optional[str]) -> str:
    raw = str(source_platform or "").strip().lower()
    if raw == "telegram":
        return "telegram"
    if raw in ("remote", "mobile", "phone"):
        return "remote"
    if raw in ("base_jump_live", "live"):
        return "base_jump_live"
    return "desktop"


def channel_label(channel: str) -> str:
    return _CHANNEL_LABELS.get(normalize_channel(channel), "Desktop")


def _extract_channel(params_raw: Any) -> str:
    if isinstance(params_raw, dict):
        return normalize_channel(params_raw.get("source_platform"))
    if isinstance(params_raw, str) and params_raw.strip():
        try:
            parsed = json.loads(params_raw)
            if isinstance(parsed, dict):
                return normalize_channel(parsed.get("source_platform"))
        except Exception:
            pass
    return "desktop"


def _clip(text: Any, limit: int = 240) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1].rstrip() + "…"


def build_channel_context_block(
    *,
    chat_id: Optional[int],
    current_channel: str,
    primary_turns: int = 6,
    secondary_turns: int = 2,
    scan_limit: int = 120,
    max_chars: int = 3400,
) -> str:
    """Build a compact, channel-prioritized recap of recent turns in *chat_id*."""
    if not chat_id:
        return ""
    active = normalize_channel(current_channel)
    active_label = channel_label(active)

    try:
        from distr.core.db import Chat, get_session

        with get_session() as db:
            rows = (
                db.query(Chat.id, Chat.params, Chat.input, Chat.response)
                .filter(Chat.parent_id == int(chat_id))
                .order_by(Chat.id.desc())
                .limit(scan_limit)
                .all()
            )
    except Exception:
        logger.debug("Channel context query unavailable", exc_info=True)
        return ""

    if not rows:
        return ""

    by_channel: dict[str, list[tuple[int, str, str]]] = {}
    for row_id, params_raw, inp, resp in rows:
        user_txt = _clip(inp, 240)
        asst_txt = _clip(resp, 240)
        if not user_txt and not asst_txt:
            continue
        ch = _extract_channel(params_raw)
        bucket = by_channel.setdefault(ch, [])
        limit = primary_turns if ch == active else secondary_turns
        if len(bucket) < limit:
            bucket.append((int(row_id), user_txt, asst_txt))

    # Only inject if there is cross-channel mixing OR primary history worth anchoring
    if not by_channel:
        return ""

    lines = [
        MARKER,
        f"Current medium: {active_label}.",
        (
            f"Prioritize the {active_label} thread below when resolving references "
            f'("it", "that", "my image", "the previous one", "fix it") or continuing a task. '
            f"Messages from other mediums are labeled separately so you retain full cross-channel awareness "
            f"without letting another medium's chatter overwrite the active {active_label} thread."
        ),
    ]

    primary_rows = list(reversed(by_channel.get(active, [])))
    if primary_rows:
        lines.append(f"Recent {active_label} thread (PRIMARY):")
        for _, u, a in primary_rows:
            if u:
                lines.append(f"  [{active_label}] User: {u}")
            if a:
                lines.append(f"  [{active_label}] Assistant: {a}")

    other_channels = [ch for ch in ("telegram", "remote", "desktop", "base_jump_live") if ch != active and by_channel.get(ch)]
    if other_channels:
        lines.append("Recent cross-channel context (SECONDARY):")
        for ch in other_channels:
            lbl = channel_label(ch)
            for _, u, a in reversed(by_channel[ch]):
                if u:
                    lines.append(f"  [{lbl}] User: {u}")
                if a:
                    lines.append(f"  [{lbl}] Assistant: {a}")

    bounded: list[str] = []
    total = 0
    for line in lines:
        if total + len(line) + 1 > max_chars - len(END_MARKER) - 2:
            break
        bounded.append(line)
        total += len(line) + 1
    bounded.append(END_MARKER)
    return "\n".join(bounded)


def refresh_channel_context(
    messages: list[dict[str, Any]],
    *,
    current_channel: str,
    chat_id: Optional[int] = None,
) -> str:
    """Replace any previous channel context block in the system message with a fresh one."""
    pattern = re.compile(r"\n*" + re.escape(MARKER) + r".*?" + re.escape(END_MARKER), flags=re.S)
    for message in messages:
        if message.get("role") == "system":
            message["content"] = pattern.sub("", str(message.get("content", "")))

    block = build_channel_context_block(chat_id=chat_id, current_channel=current_channel)
    if not block:
        return ""

    if messages and messages[0].get("role") == "system":
        messages[0]["content"] = str(messages[0].get("content", "")) + "\n\n" + block
    else:
        messages.insert(0, {"role": "system", "content": block})
    return block

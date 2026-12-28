"""Phase 6: Live-editing Telegram Flight Plan Ticker & Forum Topic Router.

Maintains ONE live-updating status card per Flight Plan in Telegram using
``edit_telegram_message`` (zero notification spam) with 1-tap inline controls
(Pause / Resume / Stop All / Peek Screen), plus optional Forum Topic routing
(#Command, #Autopilot, #Docs-Media, #Ops-Alerts).
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Literal, Mapping, Optional

TopicChannel = Literal["command", "autopilot", "docs_media", "ops_alerts"]

DEFAULT_TOPIC_MAP: dict[TopicChannel, Optional[int]] = {
    "command": None,
    "autopilot": None,
    "docs_media": None,
    "ops_alerts": None,
}


def resolve_topic_route(
    channel: TopicChannel,
    topic_map: Optional[Mapping[str, Any]] = None,
) -> Optional[int]:
    """Return the Telegram ``message_thread_id`` for ``channel``, or None for single-chat mode."""
    if not topic_map:
        return None
    raw = topic_map.get(channel)
    if raw is None:
        return None
    try:
        tid = int(raw)
        return tid if tid > 0 else None
    except (TypeError, ValueError):
        return None


def format_flight_ticker_card(plan: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Format a compact, legible Telegram status card and inline keyboard for a Flight Plan."""
    title = str(plan.get("title") or plan.get("plan_id") or "Flight Plan")
    state = str(plan.get("state") or "running").lower()
    level = str(plan.get("autonomy_level") or "L2_copilot")
    steps_used = int(plan.get("steps_used") or 0)
    max_steps = int(plan.get("max_steps") or 50)
    usd_spent = float(plan.get("usd_spent") or 0.0)
    events_seen = int(plan.get("events_seen") or 0)
    watchers = int(plan.get("active_watchers") or 0)
    last_ev = str(plan.get("last_event_summary") or "").strip()
    stop_reason = str(plan.get("stop_reason") or "").strip()

    state_tag = {
        "running": "RUNNING",
        "paused": "PAUSED",
        "stopped": "STOPPED",
        "completed": "COMPLETED",
        "failed": "FAILED",
    }.get(state, state.upper())

    lines = [
        f"Flight Plan: {title} [{state_tag}]",
        f"Autonomy: {level} | Steps: {steps_used}/{max_steps} | Cost: ${usd_spent:.2f}",
        f"Watchers: {watchers} | Events: {events_seen}",
    ]
    if last_ev:
        lines.append(f"Last event: {last_ev}")
    if stop_reason and state in ("stopped", "paused", "failed"):
        lines.append(f"Reason: {stop_reason}")

    if state == "running":
        keyboard = [
            [
                {"text": "Pause", "callback_data": "flight:pause_all"},
                {"text": "Stop All", "callback_data": "flight:stop_all"},
                {"text": "Peek Screen", "callback_data": "flight:peek"},
            ]
        ]
    elif state == "paused":
        keyboard = [
            [
                {"text": "Resume", "callback_data": "flight:resume_all"},
                {"text": "Stop All", "callback_data": "flight:stop_all"},
                {"text": "Peek Screen", "callback_data": "flight:peek"},
            ]
        ]
    else:
        keyboard = []

    return "\n".join(lines), {"inline_keyboard": keyboard}


class TelegramFlightTicker:
    """Sends one Telegram card per Flight Plan and edits it in-place on subsequent updates."""

    def __init__(
        self,
        *,
        send_fn: Callable[..., Any],
        edit_fn: Callable[..., Any],
        topic_map: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self._send_fn = send_fn
        self._edit_fn = edit_fn
        self._topic_map = dict(topic_map or {})
        self._lock = threading.Lock()
        self._message_ids: dict[str, Any] = {}

    def on_plan_status(self, plan: Mapping[str, Any]) -> dict[str, Any]:
        plan_id = str(plan.get("plan_id") or "")
        if not plan_id:
            return {"ok": False, "error": "missing plan_id"}
        text, markup = format_flight_ticker_card(plan)
        topic_id = resolve_topic_route("autopilot", self._topic_map)

        with self._lock:
            existing_msg_id = self._message_ids.get(plan_id)

        if existing_msg_id is not None:
            self._edit_fn(text, message_id=existing_msg_id, reply_markup=markup)
            return {"ok": True, "mode": "edited", "message_id": existing_msg_id, "topic_id": topic_id}

        sent_id = self._send_fn(text, reply_markup=markup, message_thread_id=topic_id)
        if sent_id is not None:
            with self._lock:
                self._message_ids[plan_id] = sent_id
        return {"ok": True, "mode": "sent", "message_id": sent_id, "topic_id": topic_id}


__all__ = [
    "DEFAULT_TOPIC_MAP",
    "TelegramFlightTicker",
    "TopicChannel",
    "format_flight_ticker_card",
    "resolve_topic_route",
]

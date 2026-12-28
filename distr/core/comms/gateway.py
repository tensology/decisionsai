"""Unified outbound CommsGateway routing owner and client messages."""

from __future__ import annotations

from collections import deque
import logging
import threading
from typing import Any

from distr.core.comms.events import CommsEvent
from distr.core.comms.voice_guard import (
    find_robotic_leaks,
    format_client_message,
    format_owner_message,
)

logger = logging.getLogger(__name__)

DEFAULT_DIGEST_QUEUE_LIMIT = 100


def _build_inline_keyboard(buttons: list[dict[str, str]]) -> dict[str, Any] | None:
    row = [
        {"text": str(btn["label"]).strip(), "callback_data": str(btn["callback_data"]).strip()}
        for btn in buttons
        if isinstance(btn, dict) and str(btn.get("label", "")).strip() and str(btn.get("callback_data", "")).strip()
    ]
    if not row:
        return None
    return {"inline_keyboard": [row]}


class CommsGateway:
    """Single entry point for rendering, leak-checking, and routing outbound comms."""

    def __init__(self, *, max_digest_items: int = DEFAULT_DIGEST_QUEUE_LIMIT) -> None:
        self._lock = threading.RLock()
        self._digest_queue: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_digest_items)))

    def get_pending_digest_items(self) -> list[dict[str, Any]]:
        """Return a snapshot of queued digest items without clearing them."""
        with self._lock:
            return [dict(item) for item in self._digest_queue]

    def consume_digest_items(self) -> list[dict[str, Any]]:
        """Return and clear all queued digest items for a commute/daily briefing."""
        with self._lock:
            items = [dict(item) for item in self._digest_queue]
            self._digest_queue.clear()
            return items

    def _enqueue_digest_item(self, event: CommsEvent, rendered: str) -> None:
        dedupe = str(event.dedupe_key or "").strip().casefold()
        entry = {
            "text": rendered,
            "project": event.project,
            "job_name": event.job_name,
            "kind": event.kind,
            "channel": event.channel,
            "dedupe_key": event.dedupe_key,
            "metadata": dict(event.metadata),
        }
        with self._lock:
            if dedupe:
                for existing in self._digest_queue:
                    if str(existing.get("dedupe_key") or "").strip().casefold() == dedupe:
                        existing.update(entry)
                        return
            self._digest_queue.append(entry)

    def render(self, event: CommsEvent) -> str:
        """Render a CommsEvent according to its audience and channel."""
        audience = str(event.audience or "owner").strip().lower()
        if audience == "client":
            parts = [p.strip() for p in (event.outcome, event.blocker, event.next_action) if str(p or "").strip()]
            raw_text = " ".join(parts)
            return format_client_message(raw_text, contact=event.contact, channel=event.channel)
        return format_owner_message(event)

    def dispatch(self, event: CommsEvent, *, manager=None) -> dict[str, Any]:
        """Render, leak-check, and route a CommsEvent. Never raises on missing manager."""
        rendered = self.render(event)
        leaks = find_robotic_leaks(rendered)
        if not rendered:
            return {
                "ok": False,
                "rendered": "",
                "route": "empty",
                "leaks": leaks,
                "reason": "empty_message",
            }

        channel = str(event.channel or "telegram").strip().lower()
        urgency = str(event.urgency or "coalesce").strip().lower()

        if channel == "telegram":
            if urgency == "digest":
                self._enqueue_digest_item(event, rendered)
                return {
                    "ok": True,
                    "rendered": rendered,
                    "route": "digest_queue",
                    "leaks": leaks,
                }

            if manager is None:
                return {
                    "ok": False,
                    "rendered": rendered,
                    "route": "unrouted",
                    "leaks": leaks,
                    "reason": "missing_manager",
                }

            if urgency == "interrupt" and event.buttons:
                reply_markup = _build_inline_keyboard(event.buttons)
                try:
                    sent = manager.send_to_telegram(text=rendered, reply_markup=reply_markup)
                    return {
                        "ok": bool(sent) if sent is not None else True,
                        "rendered": rendered,
                        "route": "telegram_interrupt_buttons",
                        "leaks": leaks,
                    }
                except Exception as exc:
                    logger.warning("CommsGateway telegram interrupt send failed", exc_info=True)
                    return {
                        "ok": False,
                        "rendered": rendered,
                        "route": "telegram_interrupt_buttons",
                        "leaks": leaks,
                        "reason": str(exc),
                    }

            try:
                from distr.core.telegram_run_record import work_digest_for

                digest = work_digest_for(manager)
                dedupe_key = (
                    str(event.dedupe_key or "").strip()
                    or ":".join(p for p in (event.project.strip(), event.job_name.strip()) if p)
                    or rendered
                )
                digest_kind = "input" if event.kind == "approval" else event.kind
                queued = digest.enqueue(
                    key=dedupe_key,
                    text=rendered,
                    kind=digest_kind,
                    project_name=event.project,
                    title=event.job_name,
                )
                if urgency == "interrupt":
                    # Ensure immediate flush even for success/info interrupts while
                    # folding any buffered completions into the same message.
                    if getattr(digest, "items", None):
                        digest.flush()
                    return {
                        "ok": bool(queued),
                        "rendered": rendered,
                        "route": "telegram_interrupt_flush",
                        "leaks": leaks,
                    }
                return {
                    "ok": bool(queued),
                    "rendered": rendered,
                    "route": "telegram_coalesce",
                    "leaks": leaks,
                }
            except Exception as exc:
                logger.warning("CommsGateway telegram digest routing failed", exc_info=True)
                return {
                    "ok": False,
                    "rendered": rendered,
                    "route": "telegram_error",
                    "leaks": leaks,
                    "reason": str(exc),
                }

        if urgency == "digest":
            self._enqueue_digest_item(event, rendered)
            return {
                "ok": True,
                "rendered": rendered,
                "route": "digest_queue",
                "leaks": leaks,
            }

        return {
            "ok": True,
            "rendered": rendered,
            "route": f"render_only:{channel}",
            "leaks": leaks,
        }


_GATEWAY_LOCK = threading.Lock()
_GATEWAY: CommsGateway | None = None


def get_comms_gateway() -> CommsGateway:
    """Return the process-wide singleton CommsGateway."""
    global _GATEWAY
    if _GATEWAY is None:
        with _GATEWAY_LOCK:
            if _GATEWAY is None:
                _GATEWAY = CommsGateway()
    return _GATEWAY

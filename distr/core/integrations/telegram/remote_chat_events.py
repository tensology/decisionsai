"""Forward live web-chat and time-entry events to the paired remote (phone) app.

The desktop web chat gets ``stream_*``/``message_added``/``transcription_progress`` on
its local ``/api/ws`` socket. The phone sits behind the relay, so those events are
re-sent over the relay websocket as ``{"type": "chat_event", "data": payload}``; the
relay forwards ``chat_event`` and ``remote_app_event`` to the paired channel.

Only sent while the remote page has been active recently (it probes presence every
10 s), and stream tokens are coalesced per chat so the relay sees at most a few
frames per second.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

CHAT_EVENTS = frozenset({
    "stream_started",
    "stream_token",
    "stream_finished",
    "stream_error",
    "message_added",
    "transcription_progress",
})
APP_TOPICS = frozenset({"time_entries", "approvals", "source_replies", "settings"})
REMOTE_ACTIVE_WINDOW_SECONDS = 60.0
TOKEN_FLUSH_SECONDS = 0.3
MAX_CONTENT_CHARS = 4000
EVENT_HISTORY_MAXLEN = 256

_lock = threading.Lock()
_token_buffers: Dict[int, list] = {}
_token_timers: Dict[int, threading.Timer] = {}
_event_seq = 0
_event_history: collections.deque = collections.deque(maxlen=EVENT_HISTORY_MAXLEN)


def latest_event_seq() -> int:
    """Return the latest monotonic event sequence number emitted to Remote."""
    with _lock:
        return _event_seq


def replay_events_since(since_seq: int) -> List[Dict[str, Any]]:
    """Return buffered chat/app events with ``seq > since_seq`` in emission order."""
    try:
        threshold = int(since_seq)
    except (TypeError, ValueError):
        threshold = 0
    with _lock:
        return [dict(item) for item in _event_history if int(item.get("seq") or 0) > threshold]


def _stamp_and_buffer(message: Dict[str, Any]) -> Dict[str, Any]:
    global _event_seq
    with _lock:
        _event_seq += 1
        seq = _event_seq
        stamped = {**message, "seq": seq}
        _event_history.append(stamped)
    return stamped


def _remote_recently_active() -> bool:
    try:
        from distr.core.notification_routing import last_surface_activity

        at = last_surface_activity("remote")
    except Exception:
        return False
    return bool(at) and (time.time() - float(at)) <= REMOTE_ACTIVE_WINDOW_SECONDS


def _manager():
    try:
        from distr.core.integrations.telegram.remote_skin import _resolve_telegram_manager

        return _resolve_telegram_manager()
    except Exception:
        return None


def _send(message: Dict[str, Any]) -> bool:
    stamped = _stamp_and_buffer(message)
    manager = _manager()
    if manager is None:
        return False
    # Prefer the direct P2P data channel when open; fall back silently to relay WS.
    try:
        peer = getattr(manager, "_webrtc_data_peer_instance", None)
        if peer is not None and peer.is_events_open() and peer.send_event(stamped):
            return True
    except Exception:
        logger.debug("WebRTC data peer event send failed; falling back to WS", exc_info=True)
    try:
        outbound = stamped
        e2ee = getattr(manager, "_remote_e2ee_session_instance", None)
        if e2ee is not None and e2ee.is_ready():
            encrypted = e2ee.encrypt(stamped)
            if encrypted is not None:
                outbound = encrypted
        return bool(manager._send_websocket_message(outbound))
    except Exception:
        logger.debug("Remote chat event send failed", exc_info=True)
        return False


def _flush_tokens(chat_id: int) -> None:
    with _lock:
        timer = _token_timers.pop(chat_id, None)
        buf = _token_buffers.pop(chat_id, None)
    if timer is not None:
        timer.cancel()
    if buf:
        _send({"type": "chat_event", "data": {"event": "stream_token", "chat_id": chat_id, "token": "".join(buf)}})


def forward_chat_event(payload: Dict[str, Any]) -> None:
    """Relay one local web-chat event to the phone (never raises)."""
    try:
        event = str(payload.get("event") or "")
        if event not in CHAT_EVENTS:
            return
        chat_id = int(payload.get("chat_id"))
        if not _remote_recently_active():
            with _lock:
                _token_buffers.pop(chat_id, None)
                timer = _token_timers.pop(chat_id, None)
            if timer is not None:
                timer.cancel()
            return
        if event == "stream_token":
            token = str(payload.get("token") or "")
            if not token:
                return
            with _lock:
                _token_buffers.setdefault(chat_id, []).append(token)
                if chat_id not in _token_timers:
                    timer = threading.Timer(TOKEN_FLUSH_SECONDS, _flush_tokens, args=(chat_id,))
                    timer.daemon = True
                    _token_timers[chat_id] = timer
                    timer.start()
            return
        # Keep order: buffered tokens go out before the terminal/other event.
        _flush_tokens(chat_id)
        data = {k: v for k, v in payload.items() if k != "type"}
        for key in ("content", "response_text"):
            value = data.get(key)
            if isinstance(value, str) and len(value) > MAX_CONTENT_CHARS:
                # The phone re-reads the thread on these events; it only needs a preview.
                data[key] = value[:MAX_CONTENT_CHARS]
        data["event"] = event
        _send({"type": "chat_event", "data": data})
    except Exception:
        logger.debug("forward_chat_event failed", exc_info=True)


def forward_topic_event(topic: str, payload: Dict[str, Any]) -> None:
    """Relay a topic event (e.g. ``time_entries`` or ``settings``) so phone updates live."""
    try:
        if topic not in APP_TOPICS:
            return
        if topic != "settings" and not _remote_recently_active():
            return
        data = {k: v for k, v in (payload or {}).items() if isinstance(v, (str, int, float, bool)) or v is None}
        data["topic"] = topic
        _send({"type": "remote_app_event", "data": data})
    except Exception:
        logger.debug("forward_topic_event failed", exc_info=True)

"""Small proposal invalidations shared by desktop and web navigation."""
from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_version = 0
_listeners: list = []


def proposal_change_version():
    with _lock:
        return _version


def register_incoming_listener(listener) -> None:
    """Register an event-driven listener notified on every incoming proposal change."""
    with _lock:
        if listener not in _listeners:
            _listeners.append(listener)


def unregister_incoming_listener(listener) -> None:
    with _lock:
        if listener in _listeners:
            _listeners.remove(listener)


def publish_incoming_change(*, event="proposal_changed", request_id=None, status="", chat_id=None):
    global _version
    with _lock:
        _version += 1
        listeners = list(_listeners)
    from distr.gui.web.workflow_events import increment_workflow_updated

    increment_workflow_updated()
    payload = {
        "type": event, "request_id": request_id, "status": status, "chat_id": chat_id,
    }
    try:
        from distr.gui.web.routes.chat import publish_topic_event_threadsafe

        publish_topic_event_threadsafe("incoming", payload)
    except Exception:
        logger.debug("Incoming change push unavailable", exc_info=True)
    for listener in listeners:
        try:
            listener(payload)
        except Exception:
            logger.debug("Incoming event listener failed", exc_info=True)

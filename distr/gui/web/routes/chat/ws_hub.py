"""WebSocket hub, topic broadcast, and incoming SQLAlchemy push listeners."""
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.responses import JSONResponse, FileResponse
from starlette.requests import ClientDisconnect, Request
from pydantic import BaseModel, ConfigDict, Field
from pathlib import Path
from typing import Optional, List, Dict, Any, Set, Iterable
from collections import defaultdict
import logging
import json
import re
import asyncio
import threading
import time
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from distr.core.db import Chat
from distr.core.chat import ChatService, record_chat_audit_event
from distr.core.chat_sidebar import (
    chat_appearance, chat_skin, set_chat_oracle_background, set_chat_sidebar_rank,
    set_chat_skin, sidebar_state, validate_chat_skin, validate_oracle_background,
)
from distr.core.chat_agents import agent_identity
from distr.core.settings import load_settings_from_db
from distr.core.agent.service_factory import resolve_voice_to_display_name
from distr.core.agent.constants import normalize_voice_provider
from distr.core.agent.services.tts.registry import tts_registry
from distr.core.chat_title_auto import (
    TITLE_REFRESH_MESSAGE_INTERVAL,
    public_conversation_title,
    maybe_refresh_chat_title as _maybe_refresh_chat_title,
    _title_auto_meta,
)
from distr.core.planning.chats import is_plan_chat
from distr.core.workflow.development_threads import (
    development_scope_identity, development_thread_metadata, development_thread_receipt_identity, is_development_thread,
)
from distr.gui.web.security import (
    is_allowed_local_origin,
    websocket_has_valid_internal_token,
    rate_limiter,
    require_internal_token_dependency,
)
from distr.gui.web.routes.chat._runtime import chat_attr, get_session, logger

# WebSocket connection manager: chat_id -> set of WebSocket instances subscribed to that chat
_chat_ws_connections: Dict[int, Set[WebSocket]] = {}
_chat_ws_lock = threading.Lock()


def _forward_to_remote_app(payload: Dict[str, Any], topic: Optional[str] = None) -> None:
    """Mirror live chat / time-entry events to the paired phone app via the relay."""
    try:
        from distr.core.integrations.telegram import remote_chat_events

        if topic is None:
            remote_chat_events.forward_chat_event(payload)
        else:
            remote_chat_events.forward_topic_event(topic, payload)
    except Exception as exc:
        logger.debug("Remote app forward failed: %s", exc)


async def broadcast_chat_event(payload: Dict[str, Any]) -> int:
    """Broadcast an already validated event to subscribers for its chat."""
    chat_id = int(payload["chat_id"])
    encoded = json.dumps(payload)
    ws_map = chat_attr("_chat_ws_connections", _chat_ws_connections)
    with _chat_ws_lock:
        conns = list(ws_map.get(chat_id, set()))
    failed = []
    for ws in conns:
        try:
            await ws.send_text(encoded)
        except Exception as exc:
            logger.debug("WebSocket send error: %s", exc)
            failed.append(ws)
    if failed:
        with _chat_ws_lock:
            registered = ws_map.get(chat_id)
            if registered is not None:
                registered.difference_update(failed)
                if not registered:
                    ws_map.pop(chat_id, None)
    chat_attr("_forward_to_remote_app", _forward_to_remote_app)(payload)
    if payload.get("event") in {"message_added", "stream_finished", "appearance_changed", "stream_started"}:
        try:
            from distr.core.events import CHAT_ROSTER_UPDATED, DEVELOPMENT_SHELL_UPDATED, get_event_bus

            bus = get_event_bus()
            bus.publish(CHAT_ROSTER_UPDATED, {"chat_id": chat_id, "event": payload.get("event")})
            bus.publish(DEVELOPMENT_SHELL_UPDATED, {"source": "chat", "chat_id": chat_id, "event": payload.get("event")})
        except Exception:
            pass
    if payload.get("event") in {"message_added", "stream_finished", "appearance_changed"}:
        await chat_attr("broadcast_topic_event", broadcast_topic_event)(
            "chat_list", {"type": "chat_list_changed", "chat_id": chat_id}
        )
    return len(conns) - len(failed)


# Topic subscribers (e.g. "incoming") on the same /api/ws socket: send {"subscribe_topic": "incoming"}.
_topic_ws_connections: Dict[str, Set[WebSocket]] = {}
INCOMING_TOPIC = "incoming"
INCOMING_MESSAGE_EVENT = "incoming_message"


async def broadcast_topic_event(topic: str, payload: Dict[str, Any]) -> int:
    """Broadcast an event to every socket subscribed to ``topic``."""
    encoded = json.dumps(payload)
    chat_attr("_forward_to_remote_app", _forward_to_remote_app)(payload, topic=topic)
    topic_map = chat_attr("_topic_ws_connections", _topic_ws_connections)
    with _chat_ws_lock:
        conns = list(topic_map.get(topic, set()))
    failed = []
    for ws in conns:
        try:
            await ws.send_text(encoded)
        except Exception as exc:
            logger.debug("WebSocket topic send error: %s", exc)
            failed.append(ws)
    if failed:
        with _chat_ws_lock:
            registered = topic_map.get(topic)
            if registered is not None:
                registered.difference_update(failed)
                if not registered:
                    topic_map.pop(topic, None)
    return len(conns) - len(failed)


def publish_topic_event_threadsafe(topic: str, payload: Dict[str, Any]):
    """Schedule a topic broadcast on the embedded server loop (no-op when it is not running)."""
    from distr.gui.web.server import get_unified_server

    server = get_unified_server()
    loop = getattr(server, "asyncio_loop", None) if server else None
    if not server or not server.is_running or loop is None or loop.is_closed():
        return None
    return asyncio.run_coroutine_threadsafe(broadcast_topic_event(topic, dict(payload)), loop)


_incoming_push_listeners_registered = False


def _register_incoming_push_listeners() -> None:
    global _incoming_push_listeners_registered
    if _incoming_push_listeners_registered:
        return
    _incoming_push_listeners_registered = True
    """Push ``incoming_message`` after a WhatsApp or Telegram message row is committed."""
    try:
        from sqlalchemy import event as sa_event
        from sqlalchemy.orm import Session as SASession
        from distr.core.db import TelegramGroupMessage, WhatsAppMessage
    except Exception as exc:  # pragma: no cover - optional at import time
        logger.debug("Incoming push listeners unavailable: %s", exc)
        return

    def _queue(channel):
        def _after_insert(_mapper, _connection, target):
            try:
                from sqlalchemy.orm import object_session

                session = object_session(target)
                if session is not None:
                    session.info.setdefault("_incoming_push", []).append((channel, getattr(target, "id", None)))
            except Exception:
                pass

        return _after_insert

    sa_event.listen(WhatsAppMessage, "after_insert", _queue("whatsapp"))
    sa_event.listen(TelegramGroupMessage, "after_insert", _queue("telegram"))

    @sa_event.listens_for(SASession, "after_commit")
    def _publish_incoming(session):
        pending = session.info.pop("_incoming_push", None)
        for channel, message_id in pending or []:
            try:
                publish_topic_event_threadsafe(
                    INCOMING_TOPIC,
                    {"type": INCOMING_MESSAGE_EVENT, "channel": channel, "message_id": message_id},
                )
            except Exception as exc:
                logger.debug("Incoming push failed: %s", exc)

    @sa_event.listens_for(SASession, "after_rollback")
    def _drop_incoming(session):
        session.info.pop("_incoming_push", None)


def publish_chat_event_threadsafe(payload: Dict[str, Any]):
    """Schedule a chat broadcast directly on the embedded server loop."""
    from distr.gui.web.server import get_unified_server

    server = get_unified_server()
    loop = getattr(server, "asyncio_loop", None) if server else None
    if not server or not server.is_running or loop is None or loop.is_closed():
        raise RuntimeError("Unified web server event loop is unavailable")
    return asyncio.run_coroutine_threadsafe(broadcast_chat_event(dict(payload)), loop)


def register_ws_routes(router: APIRouter) -> None:
    from distr.gui.web.routes.chat.timeline import _latest_turn_summary

    @router.websocket("/ws")
    async def chat_websocket(websocket: WebSocket):
        """WebSocket for real-time chat updates. Query param chat_id=N or send {"subscribe": N}; server sends {"type": "chat_updated", "chat_id": int}."""
        origin = websocket.headers.get("origin")
        if origin and not is_allowed_local_origin(origin):
            await websocket.close(code=1008, reason="Origin not allowed")
            return
        if not websocket_has_valid_internal_token(websocket):
            await websocket.close(code=1008, reason="Unauthorized")
            return
        client_ip = websocket.client.host if websocket.client else "unknown"
        if not rate_limiter.allow(
            f"chat_ws_connect:{client_ip}", limit=30, window_seconds=60
        ):
            await websocket.close(code=1013, reason="Rate limit exceeded")
            return
        await websocket.accept()
        subscribed_chat_id: Optional[int] = None
        qs = (websocket.scope.get("query_string") or b"").decode()
        if qs:
            for part in qs.split("&"):
                if "=" in part and part.split("=")[0].strip().lower() == "chat_id":
                    try:
                        subscribed_chat_id = int(part.split("=", 1)[1].strip())
                        if subscribed_chat_id < 1:
                            raise ValueError("chat_id must be positive")
                        with _chat_ws_lock:
                            _chat_ws_connections.setdefault(
                                subscribed_chat_id, set()
                            ).add(websocket)
                    except (ValueError, IndexError):
                        pass
                    break
        try:
            while True:
                data = await websocket.receive_text()
                try:
                    msg = json.loads(data)
                    if msg.get("type") == "ping":
                        await websocket.send_json(
                            {"type": "pong", "sent_at": msg.get("sent_at")}
                        )
                        continue
                    topic = msg.get("subscribe_topic")
                    if topic in {INCOMING_TOPIC, "chat_list", "time_entries"}:
                        with _chat_ws_lock:
                            _topic_ws_connections.setdefault(topic, set()).add(websocket)
                        await websocket.send_json({"type": "subscribed", "topic": topic})
                        continue
                    cid = msg.get("subscribe")
                    if cid is not None:
                        with _chat_ws_lock:
                            if (
                                subscribed_chat_id is not None
                                and subscribed_chat_id in _chat_ws_connections
                            ):
                                _chat_ws_connections[subscribed_chat_id].discard(
                                    websocket
                                )
                                if not _chat_ws_connections[subscribed_chat_id]:
                                    del _chat_ws_connections[subscribed_chat_id]
                            subscribed_chat_id = int(cid)
                            if subscribed_chat_id < 1:
                                raise ValueError("chat_id must be positive")
                            _chat_ws_connections.setdefault(
                                subscribed_chat_id, set()
                            ).add(websocket)
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
        except WebSocketDisconnect:
            pass
        finally:
            with _chat_ws_lock:
                for _topic, _conns in list(_topic_ws_connections.items()):
                    _conns.discard(websocket)
                    if not _conns:
                        _topic_ws_connections.pop(_topic, None)
                if (
                    subscribed_chat_id is not None
                    and subscribed_chat_id in _chat_ws_connections
                ):
                    _chat_ws_connections[subscribed_chat_id].discard(websocket)
                    if not _chat_ws_connections[subscribed_chat_id]:
                        del _chat_ws_connections[subscribed_chat_id]

    @router.post("/internal/notify-chat-updated")
    async def notify_chat_updated(req: Request):
        """Called by the desktop app when a chat is updated (e.g. PTT/voice). Only accepts from localhost. Body: {"chat_id": int}."""
        if req.client and req.client.host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(status_code=403, detail="Only localhost may notify")
        client_ip = req.client.host if req.client else "unknown"
        if not rate_limiter.allow(
            f"notify_chat_updated:{client_ip}", limit=120, window_seconds=60
        ):
            raise HTTPException(status_code=429, detail="Too many requests")
        try:
            body = await req.json()
            chat_id = body.get("chat_id")
            if chat_id is None:
                raise HTTPException(status_code=400, detail="chat_id required")
            chat_id = int(chat_id)
        except ClientDisconnect:
            logger.debug("notify_chat_updated: client disconnected before body read")
            return JSONResponse({"ok": False, "disconnected": True})
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="chat_id must be an integer")
        event: Dict[str, Any] = {"type": "chat_updated", "chat_id": chat_id}
        try:
            event.update(await asyncio.to_thread(_latest_turn_summary, chat_id))
        except Exception:
            logger.debug("notify_chat_updated: latest turn summary unavailable", exc_info=True)
        payload = json.dumps(event)
        with _chat_ws_lock:
            conns = list(_chat_ws_connections.get(chat_id, set()))
        for ws in conns:
            try:
                await ws.send_text(payload)
            except Exception as e:
                logger.debug("WebSocket send error: %s", e)
        await broadcast_topic_event("chat_list", {"type": "chat_list_changed", "chat_id": chat_id})
        return JSONResponse({"ok": True})

    @router.post("/internal/notify-chat-event")
    async def notify_chat_event(req: Request):
        """Called by the desktop app for real-time events: message_added, stream_started, stream_token, stream_finished. Only localhost. Body: { event, chat_id, ... }."""
        if req.client and req.client.host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(status_code=403, detail="Only localhost may notify")
        client_ip = req.client.host if req.client else "unknown"
        if not rate_limiter.allow(
            f"notify_chat_event:{client_ip}", limit=300, window_seconds=60
        ):
            raise HTTPException(status_code=429, detail="Too many requests")
        try:
            body = await req.json()
            event = body.get("event")
            chat_id = body.get("chat_id")
            if event is None or chat_id is None:
                raise HTTPException(
                    status_code=400, detail="event and chat_id required"
                )
            chat_id = int(chat_id)
        except ClientDisconnect:
            logger.debug("notify_chat_event: client disconnected before body read")
            return JSONResponse({"ok": False, "disconnected": True})
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid body")
        delivered = await broadcast_chat_event(body)
        return JSONResponse({"ok": True, "delivered": delivered})

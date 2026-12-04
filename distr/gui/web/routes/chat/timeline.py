"""Message row projection, tool/workflow trace merging, and timestamp helpers."""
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
from distr.gui.web.routes.chat._runtime import (
    chat_attr,
    get_session,
    is_development_thread,
    load_settings_from_db,
    logger,
)

def _latest_turn_summary(chat_id: int, limit: int = 8000) -> Dict[str, Any]:
    """Cheap latest-turn fields for the WS ``chat_updated`` event (one indexed query)."""
    with get_session() as session:
        root = session.get(Chat, int(chat_id))
        if root is None:
            return {}
        row = (
            session.query(Chat)
            .filter(Chat.parent_id == root.id)
            .order_by(Chat.id.desc())
            .first()
        ) or root
        try:
            params = json.loads(root.params or "{}")
        except (TypeError, ValueError):
            params = {}
        active = params.get("active_turn_chat_row_id") if isinstance(params, dict) else None
        text = row.response or ""
        return {
            "turn_id": int(row.id),
            "assistant_text": text[:limit],
            "assistant_text_truncated": len(text) > limit,
            "final": bool(text) and str(active or "") != str(row.id),
        }


def _reject_development_lifecycle(session, chat: Chat) -> None:
    if is_development_thread(session, chat):
        raise HTTPException(
            status_code=409,
            detail="Development tasks must use the Development lifecycle API.",
        )


def _voice_model_to_display_name(
    voice_provider: Optional[str], voice_model: Optional[str], settings: dict
) -> str:
    """Derive assistant display name from voice (chat or settings). Resolves ElevenLabs IDs to names."""
    tts = (settings.get("tts_provider") or "").strip()
    vp = normalize_voice_provider(voice_provider or tts)
    return resolve_voice_to_display_name(vp, voice_model or "", settings)


def _safe_json_obj(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _chat_tool_event_messages(chat: Chat) -> List[Dict[str, Any]]:
    params = _safe_json_obj(getattr(chat, "params", None))
    events = params.get("tool_events")
    if not isinstance(events, list):
        return []
    messages: List[Dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if not _is_visible_tool_event(event):
            continue
        messages.append(
            {
                "role": "tool",
                "content": event.get("result_summary") or "",
                "timestamp": event.get("timestamp"),
                "turn_chat_id": event.get("turn_chat_id"),
                "tool_event": {
                    "tool_name": event.get("tool_name") or "tool",
                    "title": event.get("title") or "Tool executed",
                    "status": event.get("status") or "completed",
                    "result_summary": event.get("result_summary") or "",
                    "result_detail": event.get("result_detail") or "",
                    "routing_path": event.get("routing_path") or "",
                    "user_text": event.get("user_text") or "",
                    "compact": _is_compact_tool_event(event),
                    "activity_style": event.get("activity_style") or "active",
                },
            }
        )
    return messages


def _is_visible_tool_event(event: Dict[str, Any]) -> bool:
    if event.get("chat_suppressed") is True:
        return False
    if event.get("chat_visible") is False:
        return False
    return True


def _is_compact_tool_event(event: Dict[str, Any]) -> bool:
    if event.get("chat_compact") is not None:
        return bool(event.get("chat_compact"))
    tool_name = (event.get("tool_name") or "").strip()
    return tool_name in {"execute_code", "file_operations", "mode_control"}


def _is_visible_workflow_event(event: Dict[str, Any]) -> bool:
    if event.get("chat_suppressed") is True:
        return False
    if event.get("chat_visible") is False:
        return False
    # Agent-chat automations already run via orchestrator + Automations hub history.
    if str(event.get("type") or "").strip().lower() == "automation_run":
        return False
    return True


def _chat_workflow_event_messages(chat: Chat) -> List[Dict[str, Any]]:
    params = _safe_json_obj(getattr(chat, "params", None))
    events = params.get("workflow_events")
    if not isinstance(events, list):
        return []
    messages: List[Dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if not _is_visible_workflow_event(event):
            continue
        messages.append(
            {
                "role": "workflow",
                "content": event.get("summary") or "",
                "timestamp": event.get("timestamp"),
                "turn_chat_id": event.get("turn_id") if type(event.get("turn_id")) is int else None,
                "workflow_event": {
                    "id": event.get("id"),
                    "run_id": event.get("run_id"),
                    "workflow_id": event.get("workflow_id"),
                    "workflow_name": event.get("workflow_name") or "Workflow",
                    "type": event.get("type") or "event",
                    "status": event.get("status") or "running",
                    "summary": event.get("summary") or "",
                    "phase": event.get("phase") or "",
                    "step_id": event.get("step_id"),
                    "step_name": event.get("step_name") or "",
                    "agent_activity": event.get("agent_activity") or {},
                },
            }
        )
    return messages


def _message_sort_key(message: Dict[str, Any]) -> str:
    ts = message.get("timestamp")
    if ts is None:
        return ""
    return ts.isoformat() if hasattr(ts, "isoformat") else str(ts)


def _timestamp_as_naive_utc(ts: Optional[datetime]) -> Optional[datetime]:
    """Normalize DB and ISO timestamps to naive UTC for safe comparison."""
    if ts is None:
        return None
    if ts.tzinfo is not None:
        return ts.astimezone(UTC).replace(tzinfo=None)
    return ts


def _api_timestamp(ts: Any) -> Optional[str]:
    """Serialize persisted timestamps for the web UI (always UTC with Z suffix)."""
    if ts is None:
        return None
    if isinstance(ts, str):
        text = ts.strip()
        if not text:
            return None
        if text.endswith("Z") or re.search(r"[+-]\d{2}:?\d{2}$", text):
            return text
        normalized = text.replace(" ", "T", 1)
        if "T" in normalized:
            return normalized + "Z"
        return text
    if isinstance(ts, datetime):
        naive = _timestamp_as_naive_utc(ts)
        return f"{naive.isoformat()}Z" if naive is not None else None
    return str(ts)


def _duration_seconds_between(started_at: Any, completed_at: Any) -> int:
    """Return a stable non-negative duration for DB or ISO timestamps."""
    def parse(value: Any) -> Optional[datetime]:
        if isinstance(value, datetime):
            return _timestamp_as_naive_utc(value)
        text = _api_timestamp(value)
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return _timestamp_as_naive_utc(parsed)

    started = parse(started_at)
    completed = parse(completed_at)
    if not started or not completed:
        return 0
    return max(0, int((completed - started).total_seconds()))


def _parse_message_timestamp(message: Dict[str, Any]) -> Optional[datetime]:
    """Parse a message timestamp for chronological insertion."""
    ts = message.get("timestamp")
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return _timestamp_as_naive_utc(ts)
    text = str(ts).strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        return _timestamp_as_naive_utc(datetime.fromisoformat(normalized))
    except ValueError:
        return None


def _insert_extra_messages(messages: List[Dict[str, Any]], extras: List[Dict[str, Any]]) -> None:
    """Insert orphan tool/workflow rows into the thread by timestamp."""
    for extra in extras:
        extra_ts = _parse_message_timestamp(extra)
        if extra_ts is None:
            messages.append(extra)
            continue
        inserted = False
        for index, msg in enumerate(messages):
            msg_ts = _parse_message_timestamp(msg)
            if msg_ts is not None and extra_ts < msg_ts:
                messages.insert(index, extra)
                inserted = True
                break
        if not inserted:
            messages.append(extra)


def _effective_context_messages(
    messages: List[Dict[str, Any]], checkpoint: Any
) -> List[Dict[str, Any]]:
    if not isinstance(checkpoint, dict) or not (checkpoint.get("summary") or "").strip():
        return messages
    try:
        checkpoint_row_id = int(checkpoint.get("chat_row_id") or 0)
        covered_row_id = int(checkpoint.get("covered_row_id", checkpoint_row_id) or 0)
    except (TypeError, ValueError):
        checkpoint_row_id = 0
        covered_row_id = 0
    effective = [{"role": "system", "content": str(checkpoint.get("summary") or "")}]
    for msg in messages:
        try:
            row_id = int(msg.get("chat_row_id") or 0)
        except (TypeError, ValueError):
            row_id = 0
        if row_id and (row_id <= covered_row_id or row_id == checkpoint_row_id):
            continue
        effective.append(msg)
    return effective


def _chat_additional_context(raw: Optional[str]) -> Dict[str, Any]:
    return _safe_json_obj(raw)


def _row_chat_marker(row: Any) -> Optional[Dict[str, Any]]:
    ctx = _chat_additional_context(getattr(row, "additional_context", None))
    marker = ctx.get("chat_marker")
    return marker if isinstance(marker, dict) else None


def _legacy_chat_marker_from_response(response: Optional[str]) -> Optional[Dict[str, Any]]:
    text = (response or "").strip()
    if text.startswith("Context compacted."):
        return {"type": "compact", "reason": "manual"}
    fork_match = re.match(
        r"^Fork started from compact checkpoint for chat #(\d+)",
        text,
    )
    if fork_match:
        return {
            "type": "fork",
            "source_chat_id": int(fork_match.group(1)),
            "compacted": True,
        }
    return None


def _divider_message_from_row(row: Any, marker: Dict[str, Any]) -> Dict[str, Any]:
    ts = getattr(row, "modified_date", None) or getattr(row, "created_date", None)
    return {
        "role": "divider",
        "timestamp": _api_timestamp(ts),
        "chat_row_id": row.id,
        "divider": dict(marker),
    }


def _append_row_messages(messages: List[Dict[str, Any]], row: Any) -> None:
    """Turn one chat thread row into user/assistant/divider API messages."""
    if getattr(row, "is_hidden", False):
        return
    marker = chat_attr("_row_chat_marker", _row_chat_marker)(row)
    if not marker and getattr(row, "response", None):
        marker = _legacy_chat_marker_from_response(row.response)
    if marker:
        if marker.get("type") == "compact" and marker.get("hide_in_source_on_fork"):
            return
        messages.append(_divider_message_from_row(row, marker))
        if marker.get("type") in {"compact", "fork"}:
            return
    if row.input:
        message = {
            "role": "user",
            "content": row.input,
            "timestamp": _api_timestamp(row.created_date),
            "chat_row_id": row.id,
        }
        try:
            params = json.loads(getattr(row, "params", None) or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            params = {}
        turn_metadata = params.get("development_turn") if isinstance(params, dict) else {}
        skill_ids = turn_metadata.get("skill_ids") if isinstance(turn_metadata, dict) else []
        if isinstance(skill_ids, list):
            message["skills"] = [str(skill_id) for skill_id in skill_ids if str(skill_id).strip()][:12]
        if getattr(row, "image", None):
            from distr.core.chat_images import chat_image_url, resolve_chat_image

            image_file = resolve_chat_image(row.image)
            if image_file:
                message["image_url"] = chat_image_url(image_file.name)
        messages.append(message)
    if row.response:
        started_at = getattr(row, "created_date", None)
        completed_at = getattr(row, "modified_date", None)
        duration_seconds = _duration_seconds_between(started_at, completed_at)
        messages.append(
            {
                "role": "assistant",
                "content": row.response,
                "timestamp": _api_timestamp(row.modified_date),
                "turn_started_at": _api_timestamp(started_at),
                "turn_duration_seconds": duration_seconds,
                "chat_row_id": row.id,
            }
        )
        _spoken_ctx = _chat_additional_context(getattr(row, "additional_context", None))
        if _spoken_ctx.get("spoken") is True:
            messages[-1]["spoken"] = True
            if _spoken_ctx.get("spoken_source_row_id") is not None:
                messages[-1]["spoken_source_row_id"] = _spoken_ctx.get("spoken_source_row_id")


def _merge_thread_rows_with_tool_and_workflow_events(
    rows: Iterable[Any], root_chat: Chat
) -> List[Dict[str, Any]]:
    """Place activity with its recorded chat row, with time ordering for legacy cards."""
    activity = _chat_tool_event_messages(root_chat) + _chat_workflow_event_messages(root_chat)
    activity_by_turn: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    extras: List[Dict[str, Any]] = []
    for message in activity:
        turn_id = message.get("turn_chat_id")
        if turn_id is None:
            extras.append(message)
        else:
            activity_by_turn[int(turn_id)].append(message)

    messages: List[Dict[str, Any]] = []
    for row in rows:
        _append_row_messages(messages, row)
        messages.extend(sorted(activity_by_turn.pop(row.id, []), key=_message_sort_key))
    for unmatched in activity_by_turn.values():
        extras.extend(unmatched)
    extras.sort(key=_message_sort_key)
    _insert_extra_messages(messages, extras)

    return messages


def _restore_development_execution_response(
    messages: List[Dict[str, Any]], development: Dict[str, Any]
) -> None:
    """Display a preserved agent result when an old Initiative notice replaced it."""
    execution = development.get("execution") if isinstance(development, dict) else {}
    summary = str((execution or {}).get("summary") or "").strip()
    if not summary:
        return
    for message in reversed(messages):
        content = str(message.get("content") or "")
        if (
            message.get("role") == "assistant"
            and "pending approval" in content.lower()
            and "automation_recommendation" in content.lower()
        ):
            message["content"] = summary
            return


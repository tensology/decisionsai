"""
API routes/endpoints for Chat web UI.

Thin public facade over ``distr.gui.web.routes.chat``. Preserves all
public/private module exports, import-time incoming push listener registration,
and monkeypatch seams (such as ``get_session``, ``_row_chat_marker``, and
``publish_chat_event_threadsafe``).
"""
from __future__ import annotations

import logging
from pathlib import Path
from fastapi import APIRouter

from distr.core.db import get_session, Chat
from distr.core.chat import ChatService, record_chat_audit_event
from distr.core.chat_sidebar import validate_chat_skin
from distr.core.chat_title_auto import maybe_refresh_chat_title as _maybe_refresh_chat_title
from distr.core.settings import load_settings_from_db
from distr.core.workflow.development_threads import is_development_thread
from distr.gui.web.routes.chat.ws_hub import (
    INCOMING_MESSAGE_EVENT,
    INCOMING_TOPIC,
    _chat_ws_connections,
    _chat_ws_lock,
    _forward_to_remote_app,
    _register_incoming_push_listeners,
    _topic_ws_connections,
    broadcast_chat_event,
    broadcast_topic_event,
    publish_chat_event_threadsafe,
    publish_topic_event_threadsafe,
    register_ws_routes,
)
from distr.gui.web.routes.chat.schemas import (
    ChatRequestModel,
    ChatSidebarOrderRequest,
    CompactChatRequest,
    CreateChatRequest,
    ForkChatRequest,
    PrimaryAvatarRequest,
    ReadChatRequest,
    ReadResponseRequest,
    SendMessageRequest,
    SpeakSpokenRequest,
    SteerTurnRequest,
    TTSGenerateRequest,
    UpdateChatRequest,
)
from distr.gui.web.routes.chat.timeline import (
    _api_timestamp,
    _append_row_messages,
    _chat_additional_context,
    _chat_tool_event_messages,
    _chat_workflow_event_messages,
    _divider_message_from_row,
    _duration_seconds_between,
    _effective_context_messages,
    _insert_extra_messages,
    _is_compact_tool_event,
    _is_visible_tool_event,
    _is_visible_workflow_event,
    _latest_turn_summary,
    _legacy_chat_marker_from_response,
    _merge_thread_rows_with_tool_and_workflow_events,
    _message_sort_key,
    _parse_message_timestamp,
    _reject_development_lifecycle,
    _restore_development_execution_response,
    _row_chat_marker,
    _safe_int,
    _safe_json_obj,
    _timestamp_as_naive_utc,
    _voice_model_to_display_name,
)
from distr.gui.web.routes.chat.usage_compaction import (
    _USAGE_STATUS_TTL_SEC,
    _cached_usage_status,
    _chat_header_stats_payload,
    _context_stats,
    _context_window_for_model,
    _elevenlabs_usage_status,
    _estimate_tokens,
    _fallback_compact_summary,
    _messages_from_rows,
    _openai_usage_status,
    _request_json,
    _summarize_chat_with_model,
    _thread_rows_for_compaction,
    _usage_status_cache,
    _usage_status_lock,
)
from distr.gui.web.routes.chat.metadata_routes import register_metadata_routes
from distr.gui.web.routes.chat.crud_routes import register_crud_routes
from distr.gui.web.routes.chat.lifecycle_routes import register_lifecycle_routes
from distr.gui.web.routes.chat.turn_tts_routes import register_turn_tts_routes

logger = logging.getLogger(__name__)

_register_incoming_push_listeners()


def create_routes(templates_dir: Path, base_path: str = "") -> APIRouter:
    """
    Create and configure API routes for chat web UI.
    The chat HTML page is served by the unified app from settings templates (same base as actions/skills/projects).
    """
    del templates_dir, base_path
    router = APIRouter()
    register_metadata_routes(router)
    register_ws_routes(router)
    register_crud_routes(router)
    register_lifecycle_routes(router)
    register_turn_tts_routes(router)
    from distr.gui.web.routes.agent_groups import register_agent_group_routes

    register_agent_group_routes(router)
    return router

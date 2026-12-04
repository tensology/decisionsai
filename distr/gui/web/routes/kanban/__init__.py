"""
API routes for Ticket Board management.

Thin public facade over ``distr.gui.web.routes.kanban``. Preserves all
public/private module exports and monkeypatch seams (such as ``get_session``
and ``_whatsapp_snapshot_directory``).
"""
from __future__ import annotations

import asyncio
import logging
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from distr.core.db import get_session
from distr.gui.web.security import is_allowed_local_origin
from distr.gui.web.routes.kanban_whatsapp import register_whatsapp_routes
from distr.gui.web.routes.kanban._runtime import (
    KANBAN_UPLOADS_DIR,
    device_identity_path as _device_identity_path,
    load_or_create_device_identity as _load_or_create_device_identity,
    relay_auth_headers as _relay_auth_headers,
    ticket_file_payload as _ticket_file_payload,
)
from distr.gui.web.routes.kanban.schemas import (
    KANBAN_SIDEBAR_DOCUMENTS_KEY,
    BoardCreate,
    BoardUpdate,
    BulkCopyLaneToBoard,
    CopyExternalTicket,
    CopyToBoard,
    EngageOrchestratorRequest,
    ExternalBoardMoveTicket,
    ExternalBoardRegister,
    ExternalTicketCreate,
    ExternalTicketUpdate,
    KanbanDocumentCreate,
    KanbanDocumentUpdate,
    LaneTicketCopyItem,
    LinkCreate,
    ProjectNotesUpdate,
    SendToCliRequest,
    SendToWorkflowRequest,
    SpawnWorkflowForTicketRequest,
    TicketCreate,
    TicketMove,
    TicketThreadDraftRequest,
    TicketTimeSpentAddRequest,
    TicketUpdate,
    TodoCreate,
    TodoUpdate,
    WorkflowTicketReorder,
    _load_kanban_sidebar_documents,
    _save_kanban_sidebar_documents,
)
from distr.gui.web.routes.kanban.whatsapp_intake import (
    _WHATSAPP_INTERNAL_MEDIA_BLOCK_RE,
    _build_whatsapp_ticket_draft,
    _clean_whatsapp_caption_for_ticket,
    _ensure_whatsapp_media_text,
    _ensure_whatsapp_messages_enriched,
    _ensure_whatsapp_snapshot_thread,
    _infer_whatsapp_ticket_priority,
    _is_whatsapp_image_type,
    _is_whatsapp_video_type,
    _is_whatsapp_voice_type,
    _latest_visible_whatsapp_message_days,
    _resolve_board_whatsapp_snapshot,
    _upsert_whatsapp_extracted_block,
    _validate_whatsapp_ticket_quality,
    _whatsapp_last_ticketed_timestamp,
    _whatsapp_link_message_filter,
    _whatsapp_media_items,
    _whatsapp_message_body,
    _whatsapp_message_day,
    _whatsapp_message_identifier_values,
    _whatsapp_message_sender,
    _whatsapp_message_timestamp,
    _whatsapp_snapshot_directory,
    _whatsapp_snapshot_group_filter,
    _whatsapp_snapshot_group_for_ticket,
    _whatsapp_snapshot_intake_stats,
    _whatsapp_snapshot_title,
    _whatsapp_ticket_quality_instructions,
    _whatsapp_unticketed_query,
    _write_whatsapp_snapshot_files,
    _yaml_scalar,
    register_whatsapp_intake_routes,
)
from distr.gui.web.routes.kanban.external_sync import (
    _apply_ticket_source_fields,
    _download_jira_issue_attachments_for_project,
    _download_trello_card_attachments_for_project,
    _emit_ticket_channel_intake,
    _find_jira_attachment,
    _html_to_plain_ticket_description,
    _import_attachments_for_orchestrator_engagement,
    _is_valid_time_tracking_value,
    _jira_board_column_config_columns,
    _jira_priority_name,
    _jira_proxy_src_attr,
    _jira_url_should_proxy,
    _jira_wiki_attachments_to_html,
    _load_json_connected_accounts,
    _parse_jira_description,
    _project_context_payload,
    _resolve_ticket_external_link_for_import,
    _safe_attachment_basename,
    _schedule_orchestrator_attachment_followup,
    _sync_local_ticket_to_external,
    _ticket_source_payload,
    _trello_with_time_block,
    _workflow_board_ticket_payload,
    esc_html,
)
from distr.gui.web.routes.kanban.thread_drafts import (
    _download_ticket_attachment,
    _prepare_external_ticket_thread_draft,
    _prepare_local_ticket_thread_draft,
    _thread_draft_attachment_payload,
    _ticket_prompt_plain_text,
    _ticket_thread_attachment_root,
    _transcribe_ticket_media,
    _write_ticket_comments,
    register_thread_draft_routes,
)
from distr.gui.web.routes.kanban.external_board_cache import (
    _BOARD_DETAIL_CACHE,
    _BOARD_DETAIL_LOCK,
    _BOARD_DETAIL_REFRESHING,
    _EXTERNAL_BOARD_LIST_CACHE,
    _EXTERNAL_BOARD_LIST_LOCK,
    _EXTERNAL_BOARD_LIST_REFRESHING,
    _EXTERNAL_BOARD_LIST_STALE_AFTER_SEC,
    _PROXY_IMAGE_CACHE,
    _PROXY_IMAGE_LOCK,
    _PROXY_IMAGE_MAX_BYTES,
    _PROXY_IMAGE_MAX_ENTRIES,
    _PROXY_IMAGE_TTL_SEC,
    _attach_external_media_links,
    _attach_external_todos,
    _build_external_board_detail_payload,
    _copy_external_ticket_into_lane,
    _external_board_activity_iso,
    _external_board_detail_cache_key,
    _external_board_detail_fetch_worker,
    _external_board_list_fetch_worker,
    _external_board_local_config_index,
    _find_existing_external_copy,
    _invalidate_external_board_detail_cache,
    _invalidate_external_board_list_cache,
    _jira_proxy_url_allowed,
    _load_external_board_remote_catalog,
    _merge_external_board_local_configs,
    _move_external_board_detail_cache_ticket,
    _overlay_external_board_local_ticket_cache,
    _proxy_external_image_sync,
    _resolve_local_destination_lane,
    _schedule_external_board_detail_refresh,
    _schedule_external_board_list_refresh,
    _sort_external_board_list,
    external_board_catalog,
)
from distr.gui.web.routes.kanban.board_routes import register_board_routes
from distr.gui.web.routes.kanban.ticket_routes import register_ticket_routes
from distr.gui.web.routes.kanban.external_board_routes import register_external_board_routes
from distr.gui.web.routes.kanban.dispatch_routes import (
    _resolve_ticket_cli_context,
    _resolve_ticket_execution_route,
    _send_ticket_to_project_impl,
    register_dispatch_routes,
)

logger = logging.getLogger(__name__)


def create_routes():
    router = APIRouter()

    register_board_routes(router)
    register_ticket_routes(router)
    register_external_board_routes(router)
    register_thread_draft_routes(router)
    register_dispatch_routes(router)
    register_whatsapp_intake_routes(router)

    register_whatsapp_routes(
        router=router,
        relay_auth_headers=_relay_auth_headers,
        load_or_create_device_identity=_load_or_create_device_identity,
    )

    @router.websocket("/tickets/ws/boards")
    async def kanban_boards_websocket(websocket: WebSocket):
        """WebSocket stream for realtime board/ticket/workflow check-in updates."""
        origin = websocket.headers.get("origin")
        if origin and not is_allowed_local_origin(origin):
            await websocket.close(code=1008, reason="Origin not allowed")
            return
        await websocket.accept()
        loop = asyncio.get_event_loop()
        from distr.gui.web.kanban_events import register_kb_websocket, unregister_kb_websocket
        register_kb_websocket(websocket, loop)
        try:
            while True:
                try:
                    await asyncio.wait_for(websocket.receive_text(), timeout=30.0)
                except asyncio.TimeoutError:
                    await websocket.send_text('{"type":"ping"}')
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            unregister_kb_websocket(websocket)

    return router

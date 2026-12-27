"""Primary agent, sidebar ordering, chat list, setup, and usage status routes."""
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
    validate_chat_skin,
)
from distr.gui.web.routes.chat.schemas import ChatSidebarOrderRequest, PrimaryAvatarRequest
from distr.gui.web.routes.chat.timeline import (
    _api_timestamp,
    _latest_turn_summary,
    _safe_json_obj,
    _voice_model_to_display_name as _default_voice_model_to_display_name,
)


def _voice_model_to_display_name(*args, **kwargs):
    return chat_attr("_voice_model_to_display_name", _default_voice_model_to_display_name)(*args, **kwargs)
from distr.gui.web.routes.chat.usage_compaction import (
    _cached_usage_status,
    _elevenlabs_usage_status,
    _openai_usage_status,
)
from distr.gui.web.routes.chat.ws_hub import broadcast_chat_event, broadcast_topic_event


def register_metadata_routes(router: APIRouter) -> None:
    @router.get('/agents/primary')
    async def get_primary_agent():
        from distr.core.chat_agents import ensure_primary_agent

        return JSONResponse({'primary_agent': ensure_primary_agent(load_settings_from_db())})

    @router.patch('/agents/primary/avatar')
    async def change_primary_avatar(body: PrimaryAvatarRequest):
        from distr.core.chat_agents import ensure_primary_agent
        from distr.core.services.settings_service import update_oracle_skin

        try:
            skin = validate_chat_skin(body.skin_name)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        if not ensure_primary_agent(load_settings_from_db()):
            raise HTTPException(409, 'Create an agent before choosing a primary avatar.')
        update_oracle_skin(skin, primary_only=True)
        return JSONResponse({'primary_agent': ensure_primary_agent(load_settings_from_db())})

    @router.put("/chats/sidebar/order", include_in_schema=False)
    @router.put("/agent-conversations/sidebar/order", summary="Update agent conversation sidebar order")
    async def update_chat_sidebar_order(body: ChatSidebarOrderRequest):
        """Save the visible chat rows in manual order, including older agentless chats."""
        from distr.core.agent_groups import group_chat_ids

        ids = body.chat_ids
        if len(set(ids)) != len(ids):
            raise HTTPException(status_code=422, detail="Duplicate chat in sidebar order.")
        with get_session() as session:
            groups = group_chat_ids(session)
            rows = session.query(Chat).filter(
                Chat.id.in_(ids), Chat.parent_id.is_(None),
                Chat.is_hidden.is_(False), Chat.is_archived.is_(False),
            )
            chats = {
                chat.id: chat for chat in rows
                if chat.id not in groups and not is_plan_chat(chat) and not is_development_thread(session, chat)
            }
            if len(chats) != len(ids):
                raise HTTPException(status_code=422, detail="Unknown chat in sidebar order.")
            for rank, chat_id in enumerate(ids):
                set_chat_sidebar_rank(chats[chat_id], rank)
            session.commit()
        return {"chat_ids": ids}

    _HEAVY_EXECUTION_LIST_KEYS = frozenset({
        "git_status_before",
        "git_status_after",
        "git_fingerprints_before",
        "git_untracked_before",
        "streamed_output",
        "outcome",
    })

    def _compact_development_execution(raw):
        if not isinstance(raw, dict) or not raw:
            return {}
        return {k: v for k, v in raw.items() if k not in _HEAVY_EXECUTION_LIST_KEYS}

    @router.get("/chats", include_in_schema=False)
    @router.get("/agents", summary="List agents")
    @router.get("/agent-conversations", summary="List agent conversations")
    def get_chats(include_archived: bool = False, surface: str = "agents"):
        """Get root conversations for exactly one owning surface."""
        from distr.core.incoming.telegram_updates import public_proposal_update_status

        try:
            normalized_surface = str(surface or "agents").strip().lower()
            if normalized_surface == "agents":
                normalized_surface = "chat"
            if normalized_surface not in {"chat", "development"}:
                raise HTTPException(status_code=422, detail="surface must be agents or development")
            with get_session() as session:
                # Get root chats (parent_id is None) that are not archived or hidden
                query = session.query(Chat).filter(Chat.parent_id == None, Chat.is_hidden == False)
                if not include_archived:
                    query = query.filter(Chat.is_archived == False)
                chats = query.order_by(Chat.modified_date.desc(), Chat.id.desc()).all()

                settings = load_settings_from_db()
                result = []
                from distr.core.agent_groups import agent_payload, group_chat_ids, orchestrator_id, ordered_agents, primary_agent_id

                group_ids = group_chat_ids(session)
                ordered = ordered_agents(session)
                agent_rank = {agent.id: index for index, agent in enumerate(ordered)}
                primary_id, orch_id = primary_agent_id(session), orchestrator_id(session)
                for chat in chats:
                    if is_plan_chat(chat) or chat.id in group_ids:
                        continue
                    owned_by_development = is_development_thread(session, chat)
                    if owned_by_development != (normalized_surface == "development"):
                        continue
                    from distr.core.workflow.development_threads import development_thread_record

                    development = development_thread_record(session, chat) if owned_by_development else {}
                    model_route = development.get("model_route") if isinstance(development.get("model_route"), dict) else {}
                    result.append(
                        {
                            "id": chat.id,
                            "title": public_conversation_title(chat.title),
                            **(sidebar_state(session, chat, settings) if not owned_by_development else {}),
                            "voice_name": _voice_model_to_display_name(chat.voice_provider, chat.voice_model, settings),
                            "created_date": chat.created_date.isoformat()
                            if chat.created_date
                            else None,
                            "modified_date": chat.modified_date.isoformat()
                            if chat.modified_date
                            else None,
                            "model_name": chat.model_name,
                            "provider": chat.provider,
                            "project_id": chat.project_id,
                            "route_mode": chat.route_mode or "auto",
                            "execution_profile": chat.execution_profile or "code",
                            "autonomy_level": chat.autonomy_level or "full",
                            "development": bool(development),
                            "development_workflow_id": development.get("workflow_id"),
                            "development_source_type": development.get("source_type"),
                            "development_ticket_id": development.get("ticket_id"),
                            "development_board_key": development.get("board_key"),
                            "development_board_provider": development.get("board_provider"),
                            "development_board_ticket_key": development.get("board_ticket_key"),
                            "development_board_ticket_title": development.get("board_ticket_title"),
                            "development_board_ticket_lane": development.get("board_ticket_lane"),
                            "development_execution": _compact_development_execution(development.get("execution")),
                            "development_subagents": development.get("subagents") or [],
                            **({"telegram_proposal_update_status": public_proposal_update_status(_safe_json_obj(chat.params))}
                               if owned_by_development else {}),
                            "ready_acknowledged_at": (
                                chat.ready_acknowledged_at.isoformat()
                                if getattr(chat, "ready_acknowledged_at", None) is not None
                                and hasattr(chat.ready_acknowledged_at, "isoformat")
                                else (str(getattr(chat, "ready_acknowledged_at", None) or "") or None)
                            ),
                            "development_time_running": bool(development.get("time_running")),
                            "development_time_seconds": max(0, int(development.get("time_seconds") or 0)),
                            "pinned": bool(development.get("pinned")),
                            "permission_profile": development.get("permission_profile") or {},
                            "remote_continuation": bool(development.get("remote_continuation")),
                            "reasoning_effort": model_route.get("reasoning_effort") or "medium",
                            "service_tier": model_route.get("service_tier") or "standard",
                            "backend": model_route.get("backend") or "",
                            "archived": bool(chat.is_archived),
                        }
                    )
                    if not owned_by_development and result[-1].get("agent_id") is None:
                        from distr.core.chat_agents import agent_identity, ensure_agent_for_chat
                        ensured = ensure_agent_for_chat(session, chat, settings)
                        if ensured is not None:
                            result[-1].update(agent_identity(session, chat.id))
                    if result[-1].get("agent_id") is not None:
                        result[-1]["agent_rank"] = agent_rank.get(result[-1]["agent_id"])
                        result[-1]["is_primary"] = result[-1]["agent_id"] == primary_id
                        result[-1]["is_orchestrator"] = result[-1]["agent_id"] == orch_id
                session.commit()
                last_chat_id = settings.get("last_chat_id")
                if last_chat_id is not None and not isinstance(last_chat_id, int):
                    try:
                        last_chat_id = int(last_chat_id)
                    except (TypeError, ValueError):
                        last_chat_id = None
                agent_current_chat_id = settings.get("agent_current_chat_id")
                if agent_current_chat_id is not None and not isinstance(
                    agent_current_chat_id, int
                ):
                    try:
                        agent_current_chat_id = int(agent_current_chat_id)
                    except (TypeError, ValueError):
                        agent_current_chat_id = None
                agents_list = [
                    agent_payload(a, primary_id=primary_id, orch_id=orch_id, order=agent_rank.get(a.id))
                    for a in ordered
                ]
                return JSONResponse(
                    {
                        "chats": result,
                        "agents": agents_list,
                        "last_chat_id": last_chat_id,
                        "agent_current_chat_id": agent_current_chat_id,
                    }
                )
        except Exception as e:
            logger.error(f"Failed to load chats: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.get("/chats/agent-setup", include_in_schema=False)
    @router.get("/agents/setup", summary="Get agent setup")
    @router.get("/agent-conversations/agent-setup", include_in_schema=False)
    async def get_agent_setup():
        """Default agent setup (model + voice) from settings for empty-state callout when no chat is selected."""
        try:
            settings = load_settings_from_db()
            provider = (settings.get("conversational_llm_provider") or "Ollama").strip()
            model_name = (settings.get("conversational_llm_model") or "").strip() or "—"
            voice_provider_raw = (settings.get("tts_provider") or "Kokoro").strip()
            voice_provider_id = normalize_voice_provider(voice_provider_raw)
            _display_map = {d.id: d.name.split(" (")[0] for d in tts_registry.all_providers()}
            voice_provider = _display_map.get(voice_provider_id, voice_provider_id.title())
            from distr.core.chat import resolve_voice_model_from_global_settings

            voice_model_raw = (
                resolve_voice_model_from_global_settings(voice_provider_id, settings) or ""
            ).strip() or "—"
            voice_model = (
                _voice_model_to_display_name(voice_provider, voice_model_raw, settings)
                if voice_model_raw != "—"
                else "—"
            )
            return JSONResponse(
                {
                    "provider": provider,
                    "model_name": model_name,
                    "voice_provider": voice_provider,
                    "voice_model": voice_model,
                }
            )

        except Exception as e:
            logger.debug("Agent setup fallback: %s", e)
            return JSONResponse(
                {
                    "provider": "—",
                    "model_name": "—",
                    "voice_provider": "—",
                    "voice_model": "—",
                }
            )

    @router.get("/chats/qualification-capabilities", include_in_schema=False)
    @router.get("/agent-conversations/qualification-capabilities", summary="Get agent conversation qualification capabilities")
    async def get_chat_qualification_capabilities():
        """Versioned handshake for channel-authentic qualification clients."""
        return JSONResponse({"intake_identity_version": 1})

    @router.get("/chats/usage-status", include_in_schema=False)
    @router.get("/agent-conversations/usage-status", summary="Get agent conversation usage status")
    async def get_chat_usage_status(
        voice_provider: str = "",
        llm_provider: str = "",
    ):
        """Provider quota/cost summaries for chat header indicators.

        API keys are read server-side from settings and never returned.
        """
        try:
            settings = load_settings_from_db()
            voice_key = normalize_voice_provider((voice_provider or "").strip())
            llm_key = (llm_provider or "").strip().lower()

            voice_usage: Optional[Dict[str, Any]] = None
            llm_usage: Optional[Dict[str, Any]] = None

            if voice_key == "elevenlabs":
                voice_usage = await asyncio.to_thread(_elevenlabs_usage_status, settings)
            if llm_key == "openai":
                llm_usage = await asyncio.to_thread(_openai_usage_status, settings)

            return JSONResponse(
                {
                    "voice": voice_usage,
                    "llm": llm_usage,
                }
            )
        except Exception as e:
            logger.debug("Usage status failed: %s", e, exc_info=True)
            return JSONResponse({"voice": None, "llm": None}, status_code=200)

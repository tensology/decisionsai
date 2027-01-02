"""Conversation read, create, update, and header-stats routes."""
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.responses import JSONResponse, FileResponse
from starlette.requests import ClientDisconnect, Request
from typing import Optional, List, Dict, Any, Set, Iterable
import json
import asyncio
from datetime import UTC, datetime

from distr.core.db import Chat
from distr.core.chat import ChatService, record_chat_audit_event
from distr.core.chat_sidebar import (
    chat_appearance, chat_skin, set_chat_oracle_background, set_chat_sidebar_rank,
    set_chat_skin, sidebar_state, validate_chat_skin, validate_oracle_background,
)
from distr.core.chat_agents import agent_identity
from distr.core.settings import load_settings_from_db
from distr.core.agent.constants import normalize_voice_provider
from distr.core.agent.services.tts.registry import tts_registry
from distr.core.chat_title_auto import (
    TITLE_REFRESH_MESSAGE_INTERVAL,
    public_conversation_title,
    maybe_refresh_chat_title as _maybe_refresh_chat_title,
    _title_auto_meta,
)
from distr.core.workflow.development_threads import (
    development_scope_identity, development_thread_metadata, development_thread_receipt_identity, is_development_thread,
)
from distr.gui.web.routes.chat._runtime import (
    chat_attr,
    get_session,
    is_development_thread,
    load_settings_from_db,
    logger,
    validate_chat_skin,
)
from distr.gui.web.routes.chat.schemas import CreateChatRequest, UpdateChatRequest
from distr.gui.web.routes.chat.timeline import (
    _api_timestamp,
    _append_row_messages,
    _chat_additional_context,
    _chat_tool_event_messages,
    _chat_workflow_event_messages,
    _duration_seconds_between,
    _merge_thread_rows_with_tool_and_workflow_events,
    _reject_development_lifecycle,
    _restore_development_execution_response,
    _safe_int,
    _safe_json_obj,
    _voice_model_to_display_name as _default_voice_model_to_display_name,
)


def _voice_model_to_display_name(*args, **kwargs):
    return chat_attr("_voice_model_to_display_name", _default_voice_model_to_display_name)(*args, **kwargs)


def _sync_agent_profile_from_chat(session, chat: Chat, *, force: bool = False) -> None:
    """Keep the owning ChatAgent's model/voice aligned with its main conversation."""
    from distr.core.chat_agents import agent_for_conversation

    owner = agent_for_conversation(session, chat.id)
    if owner is None or (owner.main_chat_id is not None and int(owner.main_chat_id) != int(chat.id)):
        return
    if owner.main_chat_id is None:
        owner.main_chat_id = chat.id
    for field in ("provider", "model_name", "voice_provider", "voice_model"):
        chat_val = getattr(chat, field, None)
        if force or (not (getattr(owner, field, None) or "").strip() and (chat_val or "").strip()):
            setattr(owner, field, chat_val)

from distr.gui.web.routes.chat.usage_compaction import (
    _chat_header_stats_payload,
    _context_stats,
    _effective_context_messages,
    _messages_from_rows,
    _thread_rows_for_compaction,
)


def register_crud_routes(router: APIRouter) -> None:
    @router.get("/chats/{chat_id}", include_in_schema=False)
    @router.get("/agent-conversations/{chat_id}", include_in_schema=False)
    @router.get("/agents/{chat_id}", summary="Get an agent")
    async def get_chat(chat_id: int, surface: str = "agents", limit: Optional[int] = None):
        """Get an agent conversation with its messages"""
        try:
            normalized_surface = str(surface or "agents").strip().lower()
            if normalized_surface == "agents":
                normalized_surface = "chat"
            if normalized_surface not in {"chat", "development"}:
                raise HTTPException(status_code=422, detail="surface must be agents or development")
            with get_session() as session:
                from distr.core.chat import _thread_root_chat_id

                root_id = _thread_root_chat_id(session, chat_id)
                root_chat = session.get(Chat, root_id)
                if not root_chat:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                owned_by_development = is_development_thread(session, root_chat)
                if owned_by_development != (normalized_surface == "development"):
                    detail = (
                        "Open this thread in Development."
                        if owned_by_development
                        else "Open this conversation in Agents."
                    )
                    raise HTTPException(status_code=409, detail=detail)

                # Get all messages in this conversation thread
                # Using recursive CTE to get all descendants
                from sqlalchemy import text

                thread_query = text("""
                    WITH RECURSIVE chat_thread AS (
                        SELECT id, parent_id, title, input, response, created_date, modified_date, model_name, provider, is_hidden, additional_context
                        FROM chats
                        WHERE id = :root_id
                        UNION ALL
                        SELECT c.id, c.parent_id, c.title, c.input, c.response, c.created_date, c.modified_date, c.model_name, c.provider, c.is_hidden, c.additional_context
                        FROM chats c
                        INNER JOIN chat_thread ct ON c.parent_id = ct.id
                    )
                    SELECT * FROM chat_thread ORDER BY created_date ASC
                """)
                rows = session.execute(thread_query, {"root_id": root_id}).fetchall()

                messages = _merge_thread_rows_with_tool_and_workflow_events(rows, root_chat)
                unavailable_attachments = []
                telegram_update_status = None
                if owned_by_development:
                    from distr.core.incoming.media import public_thread_attachments
                    from distr.core.incoming.proposals import unavailable_thread_attachment_names
                    from distr.core.incoming.telegram_updates import public_proposal_update_status

                    media = await asyncio.to_thread(public_thread_attachments, int(root_chat.id))
                    unavailable_attachments = unavailable_thread_attachment_names(root_chat, media)
                    telegram_update_status = public_proposal_update_status(_safe_json_obj(root_chat.params))
                    first_user = next((message for message in messages if message.get('role') == 'user'), None)
                    if media and first_user is not None:
                        first_user['attachments'] = media

                from distr.core.chat_turns import get_turns

                turn_state = get_turns(int(root_chat.id))
                turns_by_row = {
                    int(item.get("turn_id")): item
                    for item in (turn_state.get("turns") or [])
                    if item.get("turn_id") is not None
                }
                for message in messages:
                    if message.get("role") != "assistant" or message.get("chat_row_id") is None:
                        continue
                    turn = turns_by_row.get(int(message["chat_row_id"]))
                    if not turn or not turn.get("started_at"):
                        continue
                    message["turn_started_at"] = turn["started_at"]
                    if turn.get("completed_at"):
                        message["turn_duration_seconds"] = _duration_seconds_between(
                            turn["started_at"], turn["completed_at"]
                        )
                durable_turn_ids = {
                    int(item.get("turn_id"))
                    for item in (turn_state.get("turns") or [])
                    if item.get("turn_id") is not None
                }
                has_durable_workflow = any(
                    (event.get("metadata") or {}).get("source") == "workflow"
                    for item in (turn_state.get("turns") or [])
                    for event in (item.get("events") or [])
                )
                if durable_turn_ids:
                    messages = [
                        message
                        for message in messages
                        if not (
                            message.get("role") == "tool"
                            and _safe_int((message.get("tool_event") or {}).get("turn_chat_id"))
                            in durable_turn_ids
                        )
                        and not (message.get("role") == "workflow" and has_durable_workflow)
                    ]

                from distr.core.workflow.development_threads import development_thread_record

                development = development_thread_record(session, root_chat) if owned_by_development else {}
                if development:
                    from distr.core.stale_owner_reconcile import view_thread_execution

                    development = dict(development)
                    development["execution"] = view_thread_execution(
                        root_chat.id, development.get("execution"),
                    )
                    _restore_development_execution_response(messages, development)

                settings = load_settings_from_db()
                # Use chat row first; fall back to settings so UI always has a value
                provider = (
                    (root_chat.provider or "").strip()
                    or settings.get("conversational_llm_provider")
                    or settings.get("agent_provider")
                    or "Ollama"
                )
                model_name = (
                    (root_chat.model_name or "").strip()
                    or settings.get("conversational_llm_model")
                    or settings.get("agent_model")
                    or ""
                )
                voice_provider = (
                    (root_chat.voice_provider or "").strip()
                    or settings.get("tts_provider")
                    or "kokoro"
                )
                # Use the voice model that matches the voice provider (not a random fallback chain)
                vp_id = normalize_voice_provider(voice_provider)
                if vp_id in tts_registry:
                    desc = tts_registry.get(vp_id)
                    voice_model_raw = (root_chat.voice_model or "").strip() or (settings.get(desc.settings_key) or desc.default_voice)
                else:
                    voice_model_raw = (root_chat.voice_model or "").strip() or ""
                # Persist to chat row when we used fallback so this thread has its own LLM/voice stored (normal chat behaviour)
                if not (
                    root_chat.provider
                    and root_chat.model_name
                    and root_chat.voice_provider
                    and root_chat.voice_model
                ):
                    if not (root_chat.provider or "").strip():
                        root_chat.provider = provider
                    if not (root_chat.model_name or "").strip():
                        root_chat.model_name = model_name
                    if not (root_chat.voice_provider or "").strip():
                        root_chat.voice_provider = voice_provider
                    if not (root_chat.voice_model or "").strip():
                        root_chat.voice_model = voice_model_raw
                    _sync_agent_profile_from_chat(session, root_chat)
                    root_chat.modified_date = datetime.utcnow()
                    session.commit()
                else:
                    _sync_agent_profile_from_chat(session, root_chat)
                voice_model_display = _voice_model_to_display_name(
                    voice_provider, voice_model_raw, settings
                )
                header_payload = _chat_header_stats_payload(
                    root_chat=root_chat,
                    messages=messages,
                    provider=provider,
                    model_name=model_name,
                )
                sidebar = sidebar_state(session, root_chat, settings)
                session.commit()
                additional_context = _chat_additional_context(root_chat.additional_context)
                compact_checkpoint = additional_context.get("compact_checkpoint")
                model_route = development.get("model_route") if isinstance(development.get("model_route"), dict) else {}
                from distr.core.incoming.source_reply import (
                    has_reply_source, proactive_internal_response_ids, sent_reply_response_ids,
                )
                from distr.core.incoming.proposal_conversation import submitted_proposal_source_key
                from distr.core.db.projects import Project
                development_project = session.get(Project, root_chat.project_id) if owned_by_development and root_chat.project_id else None
                if owned_by_development:
                    from distr.core.comms.thread_summary import build_thread_executive_summary

                    sent_response_ids = sent_reply_response_ids(session, root_chat.id)
                    internal_notice_ids = proactive_internal_response_ids(session, root_chat.id)
                    for message in messages:
                        if message.get("role") != "assistant" or message.get("spoken"):
                            continue
                        response_id = message.get("chat_row_id")
                        if response_id in internal_notice_ids:
                            message["source_reply_eligible"] = False
                        if response_id in sent_response_ids:
                            message["source_reply_sent"] = True
                        turn = turns_by_row.get(int(response_id)) if response_id is not None else None
                        turn_status = str((turn or {}).get("status") or "completed").strip().lower()
                        turn_verification = None
                        for ev in reversed((turn or {}).get("events") or []):
                            meta = ev.get("metadata") if isinstance(ev, dict) else None
                            if isinstance(meta, dict) and isinstance(meta.get("verification"), dict):
                                turn_verification = meta["verification"]
                                break
                        needs_input = turn_status in {"waiting", "blocked", "needs_input"}
                        message["executive_summary"] = build_thread_executive_summary(
                            str(message.get("content") or ""),
                            status=turn_status,
                            verification=turn_verification,
                            needs_input=needs_input,
                        )
                total_messages = len(messages)
                has_more_messages = False
                visible_messages = messages
                visible_turns = turn_state["turns"]
                if limit is not None and int(limit) > 0 and total_messages > int(limit):
                    visible_messages = messages[-int(limit):]
                    has_more_messages = True
                    visible_row_ids = {
                        int(m["chat_row_id"])
                        for m in visible_messages
                        if m.get("chat_row_id") is not None
                    }
                    active_turn_id = (turn_state.get("active_turn") or {}).get("turn_id")
                    if active_turn_id is not None:
                        visible_row_ids.add(int(active_turn_id))
                    visible_turns = [
                        t for t in (turn_state.get("turns") or [])
                        if t.get("turn_id") is not None and int(t["turn_id"]) in visible_row_ids
                    ]
                from distr.core.turn_runtime.thread_steps import extract_thread_steps_state

                steps_state = extract_thread_steps_state(_safe_json_obj(root_chat.params))
                if not owned_by_development and steps_state["steps"]:
                    has_active_step = any(
                        str(s.get("status") or "").lower() == "in_progress"
                        for s in steps_state["steps"]
                    )
                    if not has_active_step:
                        # Hide legacy or prior-turn completed checklists on Agents chat reloads
                        # so old steps never appear pinned beneath unrelated later messages.
                        steps_updated_at = steps_state.get("updated_at")
                        latest_msg_ts = messages[-1].get("timestamp") if messages else None
                        is_stale = not steps_updated_at
                        if steps_updated_at and latest_msg_ts:
                            try:
                                from datetime import datetime as _dt, timezone as _tz
                                _s_dt = _dt.fromisoformat(str(steps_updated_at).replace("Z", "+00:00"))
                                if _s_dt.tzinfo is None:
                                    _s_dt = _s_dt.replace(tzinfo=_tz.utc)
                                _m_dt = (
                                    _dt.fromtimestamp(float(latest_msg_ts) / 1000.0, tz=_tz.utc)
                                    if isinstance(latest_msg_ts, (int, float))
                                    else _dt.fromisoformat(str(latest_msg_ts).replace("Z", "+00:00"))
                                )
                                if _m_dt.tzinfo is None:
                                    _m_dt = _m_dt.replace(tzinfo=_tz.utc)
                                # If the latest message happened more than 10s after steps were last updated,
                                # the checklist belongs to an earlier turn.
                                if (_m_dt - _s_dt).total_seconds() > 10.0:
                                    is_stale = True
                            except Exception:
                                is_stale = False
                        if is_stale:
                            steps_state = {"steps": [], "focus": "", "started_at": None, "updated_at": None}
                return JSONResponse(
                    {
                        "id": root_chat.id,
                        "title": header_payload["title"],
                        **sidebar,
                        "messages": visible_messages,
                        "total_messages": total_messages,
                        "has_more_messages": has_more_messages,
                        "unavailable_attachment_names": unavailable_attachments,
                        "telegram_proposal_update_status": telegram_update_status,
                        "has_reply_source": has_reply_source(root_chat),
                        "proposal_source_review_key": submitted_proposal_source_key(root_chat),
                        "provider": provider,
                        "model_name": model_name,
                        "project_id": root_chat.project_id,
                        "development_scope": development_scope_identity(
                            root_chat.project_id, development_thread_metadata(root_chat), chat_id=root_chat.id,
                        ) if owned_by_development else None,
                        "development_thread_receipt_identity": development_thread_receipt_identity(root_chat) if owned_by_development else None,
                        "development_project_name": development_project.name if development_project else None,
                        "route_mode": root_chat.route_mode or "auto",
                        "execution_profile": root_chat.execution_profile or "code",
                        "autonomy_level": root_chat.autonomy_level or "full",
                        "development": development,
                        "development_board_key": development.get("board_key"),
                        "development_board_provider": development.get("board_provider"),
                        "development_board_ticket_key": development.get("board_ticket_key"),
                        "development_board_ticket_title": development.get("board_ticket_title"),
                        "development_board_ticket_lane": development.get("board_ticket_lane"),
                        "development_steps": steps_state["steps"],
                        "development_steps_focus": steps_state["focus"],
                        "development_steps_started_at": steps_state["started_at"],
                        "pinned": bool(development.get("pinned")),
                        "permission_profile": development.get("permission_profile") or {},
                        "remote_continuation": bool(development.get("remote_continuation")),
                        "reasoning_effort": model_route.get("reasoning_effort") or "medium",
                        "service_tier": model_route.get("service_tier") or "standard",
                        "backend": model_route.get("backend") or "",
                        "archived": bool(root_chat.is_archived),
                        "ready_acknowledged_at": (
                            root_chat.ready_acknowledged_at.isoformat()
                            if getattr(root_chat, "ready_acknowledged_at", None) is not None
                            and hasattr(root_chat.ready_acknowledged_at, "isoformat")
                            else (str(getattr(root_chat, "ready_acknowledged_at", None) or "") or None)
                        ),
                        "voice_provider": voice_provider,
                        # Keep runtime/raw voice ID for agent swapping, and provide a
                        # display label separately for the UI.
                        "voice_model": voice_model_raw,
                        "voice_model_display": voice_model_display,
                        "context_stats": header_payload["context_stats"],
                        "title_auto": header_payload["title_auto"],
                        "compact_checkpoint": compact_checkpoint,
                        "active_turn": turn_state["active_turn"],
                        "turns": visible_turns,
                    }
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to load chat: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chats", include_in_schema=False)
    @router.post("/agent-conversations", include_in_schema=False)
    @router.post("/agents", summary="Create an agent")
    async def create_chat(request_data: CreateChatRequest):
        """Create a new chat via central chat_service; interrupt TTS, reload agent, optionally send starting question to LLM.
        Prefer provider/model/voice_provider/voice_model from request (web UI selection) over system settings."""
        try:
            if request_data.agent_name is not None:
                from distr.core.chat_agents import validate_agent_profile

                try:
                    validate_agent_profile(request_data.agent_name, request_data.agent_role)
                except ValueError as exc:
                    raise HTTPException(422, str(exc))
            settings = load_settings_from_db()
            try:
                skin_name = validate_chat_skin(request_data.skin_name or settings.get("selected_oracle") or "oracle")
                if request_data.oracle_background is not None:
                    validate_oracle_background(request_data.oracle_background)
            except ValueError as exc:
                raise HTTPException(422, str(exc))
            # Get provider with fallback priority: request -> conversational settings -> agent settings -> default
            raw_provider = (
                (request_data.provider or "").strip()
                or settings.get("conversational_llm_provider", None)
                or settings.get("agent_provider", None)
                or "ollama"
            )
            # Get model with fallback priority: request -> conversational settings -> agent settings -> empty
            model_name = (
                (request_data.model_name or "").strip()
                or settings.get("conversational_llm_model", None)
                or settings.get("agent_model", None)
                or ""
            )
            # Get voice provider with fallback priority: request -> tts settings -> voice settings -> default
            voice_provider = (
                (request_data.voice_provider or "").strip()
                or settings.get("tts_provider", None)
                or settings.get("voice_provider", None)
                or "kokoro"
            )

            # Normalize provider for validation
            from distr.core.chat import _normalize_provider, valid_llm_providers
            from distr.core.openai_s2s import apply_s2s_voice_defaults, is_openai_s2s_model

            provider = _normalize_provider(raw_provider)

            route_mode = (request_data.route_mode or "auto").strip().lower()
            if route_mode not in {"auto", "manual"}:
                raise HTTPException(status_code=422, detail="route_mode must be auto or manual")
            if request_data.project_id is not None:
                from distr.core.db.projects import Project

                with get_session() as session:
                    if session.get(Project, int(request_data.project_id)) is None:
                        raise HTTPException(status_code=422, detail="Selected project does not exist")

            # S2S: force OpenAI provider + Realtime voice on the chat row
            s2s_prov, voice_provider, _s2s_voice = apply_s2s_voice_defaults(
                model_name=model_name,
                voice_provider=voice_provider,
                voice_model=(request_data.voice_model or "").strip() or None,
            )
            if s2s_prov:
                provider = s2s_prov
                raw_provider = "openai"

            # Validate provider
            valid_providers = valid_llm_providers()
            if provider not in valid_providers:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid provider: {provider}. Must be one of {valid_providers}",
                )

            # Normalize voice provider to lowercase before validation
            if voice_provider:
                voice_provider = normalize_voice_provider(voice_provider)

            # Validate voice provider
            valid_voice_providers = [d.id for d in tts_registry.all_providers()] + [""]
            if voice_provider and voice_provider not in valid_voice_providers:
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid voice provider: {voice_provider}. Must be one of {valid_voice_providers}",
                )

            # Resolve voice model for the chosen provider only.
            # This avoids cross-provider fallbacks (e.g. using a Kokoro voice when
            # the selected provider is OpenAI/ElevenLabs).
            if is_openai_s2s_model(model_name):
                voice_model = _s2s_voice
            elif voice_provider and voice_provider in tts_registry:
                desc = tts_registry.get(voice_provider)
                voice_model = (request_data.voice_model or "").strip() or (
                    settings.get(desc.settings_key) or desc.default_voice
                )
            else:
                voice_model = (request_data.voice_model or "").strip()

            title = (request_data.title or "").strip() or None
            starting_question = (request_data.starting_question or "").strip() or None
            speak = request_data.speak if request_data.speak is not None else True

            chat_id, first_message = ChatService.create_new_chat(
                skin_name=skin_name,
                llm_provider=raw_provider,
                llm_model=model_name,
                tts_provider=voice_provider,
                tts_voice=voice_model,
                title=title,
                starting_question=starting_question,
                project_id=request_data.project_id,
                route_mode=route_mode,
                execution_profile=request_data.execution_profile,
                autonomy_level=request_data.autonomy_level,
                agent_name=request_data.agent_name,
                agent_role=request_data.agent_role,
                oracle_background=(request_data.oracle_background or "")
                if "oracle_background" in request_data.model_fields_set else None,
                activate=request_data.agent_name is None,
            )

            with get_session() as session:
                chat = session.get(Chat, chat_id)
                if not chat:
                    raise HTTPException(
                        status_code=500, detail="Conversation created but not found"
                    )
                chat_dict = {
                    "id": chat.id,
                    **agent_identity(session, chat.id),
                    "title": public_conversation_title(chat.title),
                    "skin_name": chat_skin(chat),
                    "provider": chat.provider,
                    "model_name": chat.model_name,
                    "voice_provider": chat.voice_provider,
                    "voice_model": chat.voice_model,
                    "project_id": chat.project_id,
                    "route_mode": chat.route_mode or "auto",
                    "execution_profile": chat.execution_profile or "code",
                    "autonomy_level": chat.autonomy_level or "full",
                }

            # Defaults for new chats come only from Settings. Do not copy this
            # thread's provider/model into conversational_llm_model, llm_model or
            # agent_model (or the matching provider keys). S2S ids are still
            # stripped if they ever landed in globals.
            try:
                from distr.core.openai_s2s import is_openai_s2s_model, strip_realtime_from_settings_models
                if is_openai_s2s_model(model_name):
                    from distr.core.settings import save_settings_to_db as _save_settings
                    _settings = load_settings_from_db()
                    if strip_realtime_from_settings_models(_settings):
                        _save_settings(_settings)
                    logger.info(
                        "Create chat: S2S model %s kept chat-scoped; globals Completions untouched",
                        model_name,
                    )
            except Exception as e:
                logger.warning("Create chat: could not tidy S2S settings: %s", e)

            try:
                from distr.core.signals import signal_manager

                if request_data.agent_name is not None:
                    # Creating an identity must not replace the primary runtime.
                    pass
                elif first_message:
                    # web_create_chat_emits_requested handler in app.py sends commands
                    # in guaranteed order: interrupt_tts -> hot_swap_llm -> process_text_input.
                    # Do NOT also emit model_hot_reload or current_chat_changed here - the latter would be sent to the agent and cancel in-flight generation.
                    signal_manager.web_create_chat_emits_requested.emit(
                        chat_id,
                        first_message,
                        speak,
                        chat_dict.get("provider"),
                        chat_dict.get("model_name"),
                        chat_dict.get("voice_provider"),
                        chat_dict.get("voice_model"),
                    )
                    logger.info(
                        "Create chat: emitted web_create_chat_emits_requested for chat_id=%s",
                        chat_id,
                    )
                else:
                    # No starting question: hot-swap agent to this chat without full process restart
                    signal_manager.web_load_chat_in_agent_requested.emit(chat_id)
                    logger.info(
                        "Create chat: emitted web_load_chat_in_agent_requested for chat_id=%s (agent will hot-swap to chat's provider/model)",
                        chat_id,
                    )
            except Exception as e:
                logger.warning(
                    "Create chat: could not emit to agent (agent may not be running): %s",
                    e,
                )

            return JSONResponse(
                {
                    **chat_dict,
                    "starting_question": first_message,
                    "message": "Conversation created successfully",
                }
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to create chat: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.patch("/chats/{chat_id}", include_in_schema=False)
    @router.patch("/agent-conversations/{chat_id}", include_in_schema=False)
    @router.patch("/agents/{chat_id}", summary="Update an agent")
    async def update_chat(chat_id: int, request_data: UpdateChatRequest, request: Request):
        """Update a chat. Persist title and thread settings (provider, model_name, voice)
        so the chat row is the source of truth. Also update global settings defaults so the
        next new chat pre-selects these choices."""
        if (
            request.url.path.rstrip("/").endswith(f"/agents/{chat_id}")
            and (request_data.name is not None or request_data.role is not None)
        ):
            from distr.core import agent_groups as ag

            try:
                updated_agent = await asyncio.to_thread(
                    ag.update_agent,
                    chat_id,
                    name=request_data.name,
                    role=request_data.role,
                )
                return JSONResponse({"agent": updated_agent})
            except ag.GroupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        try:
            response_payload: Dict[str, Any]
            previous_settings: Dict[str, Optional[str]] = {}
            settings_fields_touched = False
            with get_session() as session:
                chat = session.query(Chat).filter(Chat.id == chat_id).first()
                if not chat:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                _reject_development_lifecycle(session, chat)
                previous_settings = {
                    "provider": chat.provider,
                    "model_name": chat.model_name,
                    "voice_provider": chat.voice_provider,
                    "voice_model": chat.voice_model,
                }
                updated = False
                background_provided = "oracle_background" in request_data.model_fields_set
                if request_data.skin_name is not None or background_provided:
                    from distr.core.chat_agents import agent_for_conversation, set_agent_skin

                    try:
                        skin_name = validate_chat_skin(request_data.skin_name) if request_data.skin_name is not None else None
                        if background_provided and request_data.oracle_background is not None:
                            validate_oracle_background(request_data.oracle_background)
                    except ValueError as exc:
                        raise HTTPException(422, str(exc)) from exc

                    owner = agent_for_conversation(session, chat.id)
                    if skin_name is not None:
                        if owner:
                            set_agent_skin(session, owner, skin_name)
                        else:
                            set_chat_skin(chat, skin_name)
                    if background_provided:
                        if owner:
                            owner.oracle_background = request_data.oracle_background
                        else:
                            set_chat_oracle_background(chat, request_data.oracle_background)
                    updated = True
                    settings_fields_touched = True
                if request_data.title is not None:
                    chat.title = (request_data.title or "").strip() or None
                    context = _chat_additional_context(chat.additional_context)
                    title_auto = _title_auto_meta(context)
                    title_auto["manual"] = True
                    title_auto["updated_at"] = datetime.utcnow().isoformat()
                    context["title_auto"] = title_auto
                    chat.additional_context = json.dumps(
                        context, ensure_ascii=False, default=str
                    )
                    updated = True
                if request_data.provider is not None:
                    chat.provider = (request_data.provider or "").strip() or None
                    updated = True
                    settings_fields_touched = True
                if request_data.model_name is not None:
                    chat.model_name = (request_data.model_name or "").strip() or None
                    updated = True
                    settings_fields_touched = True
                if request_data.voice_provider is not None:
                    chat.voice_provider = (
                        request_data.voice_provider or ""
                    ).strip() or None
                    updated = True
                    settings_fields_touched = True
                if request_data.voice_model is not None:
                    chat.voice_model = (request_data.voice_model or "").strip() or None
                    updated = True
                    settings_fields_touched = True
                if "project_id" in request_data.model_fields_set:
                    chat.project_id = request_data.project_id
                    updated = True
                if request_data.route_mode is not None:
                    route_mode = request_data.route_mode.strip().lower()
                    if route_mode not in {"auto", "manual"}:
                        raise HTTPException(status_code=422, detail="route_mode must be auto or manual")
                    chat.route_mode = route_mode
                    updated = True
                if request_data.execution_profile is not None:
                    chat.execution_profile = request_data.execution_profile.strip().lower() or "code"
                    updated = True
                if request_data.autonomy_level is not None:
                    chat.autonomy_level = request_data.autonomy_level.strip().lower() or "full"
                    updated = True

                # S2S: coerce provider + Realtime voice on the chat row
                from distr.core.openai_s2s import apply_s2s_voice_defaults, is_openai_s2s_model
                if is_openai_s2s_model(chat.model_name):
                    s2s_prov, vp, vm = apply_s2s_voice_defaults(
                        model_name=chat.model_name,
                        voice_provider=chat.voice_provider,
                        voice_model=chat.voice_model,
                    )
                    if s2s_prov:
                        chat.provider = s2s_prov
                        chat.voice_provider = vp
                        chat.voice_model = vm
                        updated = True
                        settings_fields_touched = True

                if updated:
                    if settings_fields_touched:
                        _sync_agent_profile_from_chat(session, chat, force=True)
                    chat.modified_date = datetime.utcnow()
                    session.commit()

                # Read ORM fields before the session closes (avoids DetachedInstanceError).
                response_payload = {
                    "id": int(chat.id),
                    "title": public_conversation_title(chat.title),
                    **chat_appearance(session, chat),
                    "provider": chat.provider,
                    "model_name": chat.model_name,
                    "voice_provider": chat.voice_provider,
                    "voice_model": chat.voice_model,
                    "project_id": chat.project_id,
                    "route_mode": chat.route_mode or "auto",
                    "execution_profile": chat.execution_profile or "code",
                    "autonomy_level": chat.autonomy_level or "full",
                }

            # Defaults change only in Settings. PATCH must not overwrite
            # conversational_llm_model, llm_model or agent_model (or provider keys).
            try:
                if request_data.model_name and request_data.model_name.strip():
                    from distr.core.openai_s2s import is_openai_s2s_model, strip_realtime_from_settings_models
                    _m = request_data.model_name.strip()
                    if is_openai_s2s_model(_m):
                        _sett = load_settings_from_db()
                        if strip_realtime_from_settings_models(_sett):
                            from distr.core.settings import save_settings_to_db as _save_settings
                            _save_settings(_sett)
            except Exception as e:
                logger.warning("Update chat: could not tidy S2S settings: %s", e)

            if settings_fields_touched and updated:
                from distr.core.agent.tool_audit import record_chat_settings_change

                current_settings = {
                    "provider": response_payload.get("provider"),
                    "model_name": response_payload.get("model_name"),
                    "voice_provider": response_payload.get("voice_provider"),
                    "voice_model": response_payload.get("voice_model"),
                }
                record_chat_settings_change(
                    chat_id,
                    previous=previous_settings,
                    current=current_settings,
                )

            return JSONResponse({**response_payload, "message": "Conversation updated"})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to update chat: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.get("/chats/{chat_id}/header-stats", include_in_schema=False)
    @router.get("/agent-conversations/{chat_id}/header-stats", summary="Get agent conversation header stats")
    async def get_chat_header_stats(chat_id: int):
        """Lightweight header payload: title + context pressure (for live UI updates)."""
        try:
            with get_session() as session:
                root_chat = session.query(Chat).filter(Chat.id == chat_id).first()
                if not root_chat:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                _reject_development_lifecycle(session, root_chat)
                rows = _thread_rows_for_compaction(session, chat_id)
                messages = _messages_from_rows(rows)
                settings = load_settings_from_db()
                provider = (
                    (root_chat.provider or "").strip()
                    or settings.get("conversational_llm_provider")
                    or settings.get("agent_provider")
                    or "Ollama"
                )
                model_name = (
                    (root_chat.model_name or "").strip()
                    or settings.get("conversational_llm_model")
                    or settings.get("agent_model")
                    or ""
                )
                payload = _chat_header_stats_payload(
                    root_chat=root_chat,
                    messages=messages,
                    provider=provider,
                    model_name=model_name,
                )
                return JSONResponse({"id": chat_id, **payload})
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Header stats failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.get("/chats/{chat_id}/steps", include_in_schema=False)
    @router.get("/agent-conversations/{chat_id}/steps", summary="Get agent conversation steps checklist")
    async def get_chat_steps(chat_id: int):
        """Return the persisted live step checklist for a chat conversation."""
        try:
            from distr.core.turn_runtime.thread_steps import load_thread_steps_state

            state = await asyncio.to_thread(load_thread_steps_state, int(chat_id))
            return JSONResponse({"chat_id": int(chat_id), **state})
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            logger.error("Failed to load chat steps: %s", exc, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.put("/chats/{chat_id}/steps", include_in_schema=False)
    @router.put("/agent-conversations/{chat_id}/steps", summary="Update agent conversation steps checklist")
    async def put_chat_steps(chat_id: int, payload: dict):
        """Persist and broadcast the live step checklist for a chat conversation."""
        try:
            from distr.core.turn_runtime.thread_steps import load_thread_steps_state, save_thread_steps

            raw_steps = payload.get("steps") if isinstance(payload, dict) else []
            focus = payload.get("focus") if isinstance(payload, dict) and "focus" in payload else None
            saved = await asyncio.to_thread(save_thread_steps, int(chat_id), raw_steps, focus=focus, broadcast=True)
            state = await asyncio.to_thread(load_thread_steps_state, int(chat_id))
            return JSONResponse({"chat_id": int(chat_id), "steps": saved, "focus": state.get("focus", ""), "started_at": state.get("started_at")})
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except Exception as exc:
            logger.error("Failed to save chat steps: %s", exc, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

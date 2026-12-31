"""Conversation title refresh, compact, fork, delete, read, load-in-agent, and image routes."""
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.responses import JSONResponse, FileResponse
from starlette.requests import ClientDisconnect, Request
from pathlib import Path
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
from distr.core.settings import load_settings_from_db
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
)
from distr.gui.web.routes.chat.schemas import (
    CompactChatRequest,
    ForkChatRequest,
    ReadChatRequest,
)
from distr.gui.web.routes.chat.timeline import (
    _api_timestamp,
    _append_row_messages,
    _chat_additional_context,
    _divider_message_from_row,
    _effective_context_messages,
    _reject_development_lifecycle,
    _row_chat_marker,
    _safe_json_obj,
)
from distr.gui.web.routes.chat.usage_compaction import (
    _chat_header_stats_payload,
    _context_stats,
    _fallback_compact_summary,
    _messages_from_rows,
    _summarize_chat_with_model as _default_summarize_chat_with_model,
    _thread_rows_for_compaction,
)

_default_maybe_refresh_chat_title = _maybe_refresh_chat_title


def _maybe_refresh_chat_title(*args, **kwargs):
    return chat_attr("_maybe_refresh_chat_title", _default_maybe_refresh_chat_title)(*args, **kwargs)


def _summarize_chat_with_model(*args, **kwargs):
    return chat_attr("_summarize_chat_with_model", _default_summarize_chat_with_model)(*args, **kwargs)


def register_lifecycle_routes(router: APIRouter) -> None:
    @router.post("/chats/{chat_id}/refresh-title", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/refresh-title", summary="Refresh agent conversation title")
    async def refresh_chat_title(chat_id: int, force: bool = False):
        """Suggest and persist a short title from recent conversation intent."""
        try:
            settings = load_settings_from_db()
            with get_session() as session:
                root_chat = session.query(Chat).filter(Chat.id == chat_id).first()
                if not root_chat:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                _reject_development_lifecycle(session, root_chat)
                rows = _thread_rows_for_compaction(session, chat_id)
                messages = _messages_from_rows(sorted(rows, key=lambda row: row.id))
                provider = (
                    (root_chat.provider or "").strip()
                    or settings.get("conversational_llm_provider")
                    or "Ollama"
                )
                model_name = (
                    (root_chat.model_name or "").strip()
                    or settings.get("conversational_llm_model")
                    or settings.get("agent_model")
                    or ""
                )
                new_title = _maybe_refresh_chat_title(
                    session,
                    root_chat,
                    messages,
                    settings=settings,
                    force=bool(force),
                )
                payload = _chat_header_stats_payload(
                    root_chat=root_chat,
                    messages=messages,
                    provider=provider,
                    model_name=model_name,
                )
                return JSONResponse(
                    {
                        "id": chat_id,
                        "updated": bool(new_title),
                        "title": payload["title"],
                        "context_stats": payload["context_stats"],
                        "compact_checkpoint": payload["compact_checkpoint"],
                        "title_auto": payload["title_auto"],
                    }
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Refresh chat title failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chats/{chat_id}/compact", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/compact", summary="Compact an agent conversation")
    async def compact_chat(chat_id: int, request_data: CompactChatRequest):
        """Create a visible, orchestrator-backed compact checkpoint for this chat."""
        try:
            settings = load_settings_from_db()
            with get_session() as session:
                root = session.query(Chat).filter(Chat.id == chat_id).first()
                if not root:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                _reject_development_lifecycle(session, root)
                rows = _thread_rows_for_compaction(session, chat_id)
                messages = _messages_from_rows(rows)
                provider = (
                    (request_data.provider or "").strip()
                    or (root.provider or "").strip()
                    or settings.get("conversational_llm_provider")
                    or "Ollama"
                )
                model_name = (
                    (request_data.model_name or "").strip()
                    or (root.model_name or "").strip()
                    or settings.get("conversational_llm_model")
                    or ""
                )
                covered_row_id = max(int(row.id) for row in rows)
                previous_checkpoint = _chat_additional_context(root.additional_context).get("compact_checkpoint")

            summary, summary_source = await asyncio.to_thread(
                _summarize_chat_with_model,
                messages, provider=provider, model_name=model_name, settings=settings,
            )
            with get_session() as session:
                root = session.get(Chat, chat_id)
                if not root:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                _reject_development_lifecycle(session, root)
                context = _chat_additional_context(root.additional_context)
                if context.get("compact_checkpoint") != previous_checkpoint:
                    raise HTTPException(status_code=409, detail="This chat was already compacted.")
                latest_rows = _thread_rows_for_compaction(session, chat_id)
                covered_rows = [row for row in latest_rows if int(row.id) <= covered_row_id]
                if _messages_from_rows(covered_rows) != messages:
                    raise HTTPException(status_code=409, detail="Conversation history changed during compaction. Retry to include those changes.")
                stats = _context_stats(messages, provider, model_name)
                compact_reason = (request_data.reason or "manual").strip() or "manual"
                notice = (
                    "Context compacted. The agent will use this checkpoint for older "
                    "conversation state:\n\n"
                    + summary
                )
                checkpoint_row = Chat(
                    parent_id=root.id,
                    title=None,
                    input=None,
                    response=notice,
                    provider=root.provider,
                    model_name=root.model_name,
                    voice_provider=root.voice_provider,
                    voice_model=root.voice_model,
                    additional_context=json.dumps(
                        {
                            "chat_marker": {
                                "type": "compact",
                                "reason": compact_reason,
                                "hide_in_source_on_fork": compact_reason == "fork",
                            }
                        },
                        ensure_ascii=False,
                    ),
                    created_date=datetime.utcnow(),
                    modified_date=datetime.utcnow(),
                )
                session.add(checkpoint_row)
                session.flush()
                checkpoint = {
                    "active": True,
                    "summary": summary,
                    "summary_source": summary_source,
                    "provider": provider,
                    "model_name": model_name,
                    "chat_row_id": int(checkpoint_row.id),
                    "covered_row_id": covered_row_id,
                    "message_count": stats["message_count"],
                    "estimated_tokens": stats["estimated_tokens"],
                    "context_window": stats["context_window"],
                    "percent_used_before": stats["percent_used"],
                    "created_at": datetime.utcnow().isoformat(),
                    "reason": compact_reason,
                }
                context["compact_checkpoint"] = checkpoint
                root.additional_context = json.dumps(context, ensure_ascii=False, default=str)
                root.modified_date = datetime.utcnow()
                checkpoint_row_id = int(checkpoint_row.id)
                refreshed_messages = _messages_from_rows(sorted(latest_rows, key=lambda row: row.id)) + [
                    {"role": "assistant", "content": notice, "chat_row_id": checkpoint_row_id}
                ]
                _maybe_refresh_chat_title(
                    session,
                    root,
                    refreshed_messages,
                    settings=settings,
                    force=True,
                )
                session.commit()

            record_chat_audit_event(
                chat_id=int(chat_id),
                chat_row_id=checkpoint_row_id,
                role="assistant",
                content=notice,
            )
            try:
                from distr.core.orchestrator import emit_event

                emit_event(
                    source="chat",
                    event_type="chat_context_compacted",
                    status="checkpoint_created",
                    summary=f"Chat #{chat_id} compacted into checkpoint row #{checkpoint_row_id}.",
                    payload={"thread_id": str(chat_id), "chat_id": chat_id, **checkpoint},
                    evidence={"summary": summary},
                )
            except Exception:
                logger.debug("Orchestrator compact event failed", exc_info=True)
            try:
                from distr.core.signals import signal_manager

                signal_manager.web_chat_compacted.emit(chat_id)
                signal_manager.chat_updated.emit(chat_id)
            except Exception:
                logger.debug("Compact context refresh signal failed", exc_info=True)
            return JSONResponse({"ok": True, "checkpoint": checkpoint})
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Compact chat failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chats/{chat_id}/fork", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/fork", summary="Fork an agent conversation")
    async def fork_chat(chat_id: int, request_data: ForkChatRequest):
        """Compact current chat, then create a new chat with the same settings and checkpoint context."""
        try:
            compact_result = await compact_chat(
                chat_id,
                CompactChatRequest(
                    provider=request_data.provider,
                    model_name=request_data.model_name,
                    reason="fork",
                ),
            )
            compact_payload = json.loads(compact_result.body.decode("utf-8"))
            checkpoint = compact_payload.get("checkpoint") or {}
            with get_session() as session:
                source = session.query(Chat).filter(Chat.id == chat_id).first()
                if not source:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                source_title = (source.title or "").strip() or f"Chat #{chat_id}"
                title = (request_data.title or "").strip() or f"{source_title} fork"
                fork = Chat(
                    parent_id=None,
                    title=title,
                    input=None,
                    response=None,
                    provider=source.provider,
                    model_name=source.model_name,
                    voice_provider=source.voice_provider,
                    voice_model=source.voice_model,
                    project_id=source.project_id,
                    route_mode=source.route_mode,
                    execution_profile=source.execution_profile,
                    autonomy_level=source.autonomy_level,
                    params=source.params,
                    created_date=datetime.utcnow(),
                    modified_date=datetime.utcnow(),
                )
                session.add(fork)
                session.flush()
                seed = Chat(
                    parent_id=fork.id,
                    title=None,
                    input=None,
                    response=None,
                    provider=fork.provider,
                    model_name=fork.model_name,
                    voice_provider=fork.voice_provider,
                    voice_model=fork.voice_model,
                    additional_context=json.dumps(
                        {
                            "chat_marker": {
                                "type": "fork",
                                "source_chat_id": int(chat_id),
                                "source_title": source_title,
                                "compacted": True,
                            }
                        },
                        ensure_ascii=False,
                    ),
                    created_date=datetime.utcnow(),
                    modified_date=datetime.utcnow(),
                )
                session.add(seed)
                session.flush()
                fork_id = int(fork.id)
                seed_id = int(seed.id)
                fork.additional_context = json.dumps(
                    {
                        "compact_checkpoint": {
                            **checkpoint,
                            "source_chat_id": int(chat_id),
                            "fork_seed": True,
                            "chat_row_id": seed_id,
                        }
                    },
                    ensure_ascii=False,
                    default=str,
                )
                try:
                    fork_params = json.loads(fork.params or "{}")
                except (TypeError, json.JSONDecodeError):
                    fork_params = {}
                if isinstance(fork_params.get("development"), dict):
                    fork_params["development"] = {
                        **fork_params["development"],
                        "forked_from_chat_id": int(chat_id),
                        "pinned": False,
                    }
                    fork.params = json.dumps(fork_params, ensure_ascii=False, default=str)
                session.commit()

            record_chat_audit_event(
                chat_id=fork_id,
                chat_row_id=seed_id,
                role="assistant",
                content=f"Fork started from compact checkpoint for chat #{chat_id}.",
            )
            try:
                from distr.core.orchestrator import emit_event

                emit_event(
                    source="chat",
                    event_type="chat_fork_created",
                    status="created",
                    summary=f"Chat #{chat_id} forked into chat #{fork_id}.",
                    payload={
                        "source_chat_id": chat_id,
                        "fork_chat_id": fork_id,
                        "checkpoint": checkpoint,
                    },
                )
            except Exception:
                logger.debug("Orchestrator fork event failed", exc_info=True)
            try:
                from distr.core.settings import load_settings_from_db, save_settings_to_db

                current = load_settings_from_db()
                current["last_chat_id"] = fork_id
                current["agent_current_chat_id"] = fork_id
                save_settings_to_db(current)
                from distr.core.signals import signal_manager

                signal_manager.web_load_chat_in_agent_requested.emit(fork_id)
            except Exception:
                logger.debug("Fork hot-swap signal failed", exc_info=True)
            return JSONResponse({"ok": True, "id": fork_id, "checkpoint": checkpoint})
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Fork chat failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.delete("/chats/{chat_id}", include_in_schema=False)
    @router.delete("/agent-conversations/{chat_id}", include_in_schema=False)
    @router.delete("/agents/{chat_id}", summary="Delete an agent")
    async def delete_chat(chat_id: int, request: Request, confirm: Optional[int] = None):
        """Delete a chat and every thread-owned Development relationship.

        Agent conversations are only deleted when ``confirm`` names this exact
        conversation id (the UI's own confirm dialog passes it).
        """
        if confirm is None and request.url.path.rstrip("/").endswith(f"/agents/{chat_id}"):
            from distr.core import agent_groups as ag
            from distr.core.db import ChatAgent

            with get_session() as session:
                is_roster_agent = session.get(ChatAgent, int(chat_id)) is not None
            if is_roster_agent:
                try:
                    return JSONResponse(await asyncio.to_thread(ag.delete_agent, chat_id))
                except ag.GroupError as exc:
                    status = 404 if "not found" in str(exc) else 409
                    raise HTTPException(status_code=status, detail=str(exc)) from exc
        try:
            with get_session() as session:
                chat = session.query(Chat).filter(Chat.id == chat_id).first()
                if not chat:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                from distr.core.chat_agents import primary_agent

                primary = primary_agent(session)
                if primary and primary.main_chat_id == chat_id:
                    raise HTTPException(409, "The primary agent's main conversation cannot be deleted.")
                _reject_development_lifecycle(session, chat)
                if confirm is None or int(confirm) != int(chat_id):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"Agent conversation {chat_id} was not deleted: deleting an agent "
                            f"conversation needs explicit confirmation (confirm={chat_id})."
                        ),
                    )
                from distr.core.chat import cleanup_chat_dependencies
                from distr.core.db import AgentConversation, ChatAgent, ChatAgentPrefs, ChatGroupMember

                owned_agents = (
                    session.query(ChatAgent)
                    .filter(ChatAgent.main_chat_id == chat_id)
                    .all()
                )
                cleanup_chat_dependencies(
                    session,
                    chat_id,
                    delete_owned_ticket=True,
                    delete_owned_workflows=True,
                )
                session.query(AgentConversation).filter(
                    AgentConversation.chat_id == chat_id
                ).delete(synchronize_session=False)
                for owned in owned_agents:
                    session.query(AgentConversation).filter(
                        AgentConversation.agent_id == owned.id
                    ).delete(synchronize_session=False)
                    session.query(ChatGroupMember).filter(
                        ChatGroupMember.agent_id == owned.id
                    ).delete(synchronize_session=False)
                    session.query(ChatAgentPrefs).filter(
                        ChatAgentPrefs.agent_id == owned.id
                    ).delete(synchronize_session=False)
                    session.delete(owned)
                session.delete(chat)
                session.commit()
                from distr.core.chat import remove_chat_transcript_audit_events

                remove_chat_transcript_audit_events(chat_id)
                return JSONResponse({"message": "Conversation deleted successfully"})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to delete chat: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chats/{chat_id}/read", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/read", summary="Mark agent conversation read")
    async def mark_chat_read(chat_id: int, request_data: ReadChatRequest):
        with get_session() as session:
            root = session.get(Chat, chat_id)
            if not root:
                raise HTTPException(404, "Conversation not found")
            _reject_development_lifecycle(session, root)
            result = sidebar_state(session, root, load_settings_from_db(), mark_read=request_data.reply_id)
            session.commit()
        return JSONResponse(result)

    @router.post("/chats/{chat_id}/load-in-agent", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/load-in-agent", include_in_schema=False)
    @router.post("/agents/{chat_id}/load-in-agent", include_in_schema=False)
    @router.post("/agents/{chat_id}/load", summary="Load an agent")
    async def load_chat_in_agent(chat_id: int):
        """Load this chat into the agent (set as current). Persist last_chat_id so the agent picks up this chat's voice on reload."""
        try:
            with get_session() as session:
                root = session.query(Chat).filter(Chat.id == chat_id).first()
                if not root:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                if is_development_thread(session, root):
                    raise HTTPException(
                        status_code=409,
                        detail="Development tasks cannot be loaded in Agents.",
                    )
            # Persist last_chat_id and agent_current_chat_id so: (1) agent picks up this chat's voice on reload,
            # (2) web sidebar can show which chat is "In agent" (loadChats returns agent_current_chat_id).
            try:
                from distr.core.settings import (
                    load_settings_from_db,
                    save_settings_to_db,
                )

                settings = load_settings_from_db()
                settings["last_chat_id"] = chat_id
                settings["agent_current_chat_id"] = chat_id
                save_settings_to_db(settings)
                from distr.core.chat_agents import sync_primary_to_live_chat
                sync_primary_to_live_chat(chat_id)
                logger.info(
                    "Load-in-agent: persisted last_chat_id and agent_current_chat_id=%s and synced primary star",
                    chat_id,
                )
            except Exception as e:
                logger.warning(
                    "Load-in-agent: could not persist last_chat_id/agent_current_chat_id: %s",
                    e,
                )
            try:
                from distr.core.signals import signal_manager

                # Hot-swap agent to this chat without triggering reload_agent_session
                signal_manager.web_load_chat_in_agent_requested.emit(chat_id)
                logger.info(
                    "Load-in-agent: emitted web_load_chat_in_agent_requested for chat_id=%s (agent will hot-swap to chat's provider/model)",
                    chat_id,
                )
            except Exception as e:
                logger.warning("Failed to load chat in agent: %s", e, exc_info=True)
                raise HTTPException(status_code=500, detail="Agent not available")
            return JSONResponse({"loaded": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Load-in-agent failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chat-images", include_in_schema=False)
    @router.post("/agent-attachments", summary="Upload agent conversation image")
    async def upload_chat_image(file: UploadFile = File(...)):
        """Store one Oracle chat image (jpeg/png/gif/webp, <=8 MB, magic-byte checked)."""
        from distr.core.chat_images import MAX_CHAT_IMAGE_BYTES, ChatImageError, REJECT_MESSAGE, store_chat_image

        data = await file.read(MAX_CHAT_IMAGE_BYTES + 1)
        if len(data) > MAX_CHAT_IMAGE_BYTES:
            return JSONResponse({"detail": REJECT_MESSAGE}, status_code=413)
        try:
            stored = store_chat_image(data)
        except ChatImageError as e:
            return JSONResponse({"detail": str(e)}, status_code=415)
        stored["original_name"] = Path(str(file.filename or "image")).name[:255]
        return JSONResponse(stored)

    @router.get("/chat-images/{name}", include_in_schema=False)
    @router.get("/agent-attachments/{name}", summary="Get agent conversation image")
    async def get_chat_image(name: str):
        from distr.core.chat_images import resolve_chat_image

        path = resolve_chat_image(name)
        if not path:
            raise HTTPException(status_code=404, detail="Image not found")
        return FileResponse(str(path))

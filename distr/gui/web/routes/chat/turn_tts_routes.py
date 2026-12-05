"""Live turn dispatch, steering, cancel, TTS playback, and model/voice catalog routes."""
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
from distr.gui.web.routes.chat.schemas import (
    ReadResponseRequest,
    SendMessageRequest,
    SpeakSpokenRequest,
    SteerTurnRequest,
    TTSGenerateRequest,
)
from distr.gui.web.routes.chat.timeline import (
    _api_timestamp,
    _reject_development_lifecycle,
    _safe_json_obj,
)
from distr.gui.web.routes.chat.ws_hub import (
    broadcast_chat_event,
    broadcast_topic_event,
    publish_chat_event_threadsafe,
)


def register_turn_tts_routes(router: APIRouter) -> None:
    @router.post("/chats/{chat_id}/send-to-agent", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/send-to-agent", include_in_schema=False)
    @router.post("/agents/{chat_id}/send-to-agent", include_in_schema=False)
    @router.post("/agents/{chat_id}/send", summary="Send a message to an agent")
    async def send_to_agent(chat_id: int, request_data: SendMessageRequest, wait: bool = False, timeout: Optional[float] = None):
        """Send the message to the agent. Persist the user message to the DB immediately so it survives refresh; then emit to agent for LLM + TTS.
        Always use this chat's provider/model from DB when not provided in request."""
        try:
            with get_session() as session:
                root = session.query(Chat).filter(Chat.id == chat_id).first()
                if not root:
                    raise HTTPException(status_code=404, detail="Conversation not found")
                if is_development_thread(session, root):
                    raise HTTPException(
                        status_code=409,
                        detail="Development tasks cannot receive messages from Agents.",
                    )
                provider = (
                    getattr(request_data, "provider", None) or ""
                ).strip() or None
                model_name = (
                    getattr(request_data, "model_name", None) or ""
                ).strip() or None
                if not provider or not model_name:
                    provider = provider or (
                        root.provider if root.provider else "Ollama"
                    )
                    model_name = model_name or (root.model_name or "")
                # Persist displayed voice to chat so agent persona matches (e.g. "I'm Adam" when voice is Adam).
                voice_provider = (
                    getattr(request_data, "voice_provider", None) or ""
                ).strip() or None
                voice_model = (
                    getattr(request_data, "voice_model", None) or ""
                ).strip() or None
                if voice_provider is not None or voice_model is not None:
                    if voice_provider is not None:
                        root.voice_provider = voice_provider
                    if voice_model is not None:
                        root.voice_model = voice_model
                    session.commit()
                    logger.info(
                        "Send-to-agent: updated chat voice to provider=%s model=%s",
                        root.voice_provider,
                        root.voice_model,
                    )
            display_message = (getattr(request_data, "message", None) or "").strip()
            if not display_message:
                raise HTTPException(status_code=400, detail="Message is required")
            agent_message = (
                getattr(request_data, "agent_message", None) or ""
            ).strip() or display_message
            uploaded_image = None
            if request_data.image_path:
                from distr.core.chat_images import REJECT_MESSAGE, resolve_chat_image

                uploaded_image = resolve_chat_image(request_data.image_path)
                if not uploaded_image:
                    raise HTTPException(status_code=400, detail=REJECT_MESSAGE)
            speak_val = getattr(request_data, "speak", None)
            # Default True when omitted so TTS plays; only disable when explicitly false
            speak = False if speak_val in (False, "false", "False", 0, "0") else True

            # Validate provider if provided
            if provider is not None and provider.strip():
                from distr.core.chat import _normalize_provider, valid_llm_providers

                norm_provider = _normalize_provider(provider)
                valid_providers = valid_llm_providers()
                if norm_provider not in valid_providers:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid provider: {provider}. Must be one of {valid_providers}",
                    )

            # Validate voice provider if provided
            valid_voice_providers = [d.id for d in tts_registry.all_providers()] + ["", None]
            vp_normalized = normalize_voice_provider(voice_provider) if voice_provider else voice_provider
            if (
                vp_normalized is not None
                and vp_normalized.strip()
                and vp_normalized not in valid_voice_providers
            ):
                raise HTTPException(
                    status_code=400,
                    detail=f"Invalid voice provider: {voice_provider}. Must be one of {valid_voice_providers}",
                )
            from distr.gui.web.routes.api_extensions import max_thread_row_id, turn_response_fields

            after_row_id = await asyncio.to_thread(max_thread_row_id, chat_id)
            # NOTE: Do NOT load_settings_from_db/save_settings_to_db here.
            # The agent command handler already sets agent_current_chat_id when
            # processing the hot-swap.  Doing a full settings round-trip on every
            # message adds ~50-100ms of unnecessary SQLite I/O.
            viewed_chat_id = None
            viewed_or_row_model = None
            try:
                settings = load_settings_from_db()
                viewed_chat_id = settings.get("agent_current_chat_id")
                last_viewed = settings.get("last_chat_id")
            except Exception:
                settings = {}
                last_viewed = None
            try:
                with get_session() as session:
                    live_row = session.get(Chat, int(chat_id))
                    viewed_or_row_model = (live_row.model_name or "") if live_row else ""
            except Exception:
                viewed_or_row_model = ""
            if (
                (last_viewed not in (None, chat_id) and int(last_viewed or 0) != int(chat_id))
                or (viewed_chat_id not in (None, chat_id) and int(viewed_chat_id or 0) != int(chat_id))
                or (
                    (model_name or "").strip()
                    and viewed_or_row_model
                    and (model_name or "").strip() != viewed_or_row_model.strip()
                )
            ):
                logger.info(
                    "Chat routing mismatch: viewed_chat_id=%s live_or_request_chat_id=%s "
                    "starred_chat_id=%s request_model=%s ran_model=%s",
                    last_viewed,
                    chat_id,
                    viewed_chat_id,
                    model_name,
                    viewed_or_row_model,
                )
            logger.info(
                "Send-to-agent: chat_id=%s, speak=%s, provider=%s, model=%s, display_len=%s, agent_len=%s",
                chat_id,
                speak,
                provider,
                model_name,
                len(display_message),
                len(agent_message),
            )
            try:
                from distr.core.kanban.ticket_orchestrator_engagement import (
                    send_ticket_engagement_to_agent,
                )

                if agent_message != display_message:
                    send_ticket_engagement_to_agent(
                        chat_id,
                        display_message,
                        agent_message,
                        speak=speak,
                        provider=provider,
                        model_name=model_name,
                    )
                else:
                    from distr.core.signals import signal_manager

                    intake_context: Dict[str, Any] = {}
                    if request_data.intake_source_message_id:
                        intake_context["source_message_id"] = request_data.intake_source_message_id
                    if request_data.intake_requested_outcome:
                        intake_context["requested_outcome"] = request_data.intake_requested_outcome
                    if isinstance(request_data.intake_metadata, dict):
                        intake_context["metadata"] = request_data.intake_metadata
                    signal_options: Dict[str, Any] = {}
                    if intake_context:
                        signal_options["work_intake"] = intake_context
                    if request_data.origin_surface:
                        signal_options["origin_surface"] = request_data.origin_surface
                    if request_data.origin_request_id:
                        signal_options["origin_request_id"] = request_data.origin_request_id
                    if request_data.input_type:
                        signal_options["input_type"] = request_data.input_type
                    if uploaded_image:
                        signal_options["uploaded_image_path"] = str(uploaded_image)

                    signal_manager.web_send_to_agent_requested.emit(
                        chat_id,
                        agent_message,
                        speak,
                        provider,
                        model_name,
                        signal_options or None,
                    )
                logger.info(
                    "Send-to-agent: emitted web_send_to_agent_requested for chat_id=%s",
                    chat_id,
                )
            except HTTPException:
                raise
            except Exception as e:
                logger.warning("Failed to send to agent: %s", e, exc_info=True)
                raise HTTPException(status_code=500, detail="Agent not available")
            response_payload = {
                "sent": True,
                "intake_source_message_id": request_data.intake_source_message_id,
            }
            # The agent process persists the user row asynchronously; resolve its
            # id (turn_id) and optionally block until the reply is final.
            try:
                response_payload.update(
                    await turn_response_fields(
                        chat_id,
                        turn_id=None,
                        after_row_id=after_row_id,
                        message=agent_message,
                        wait=bool(wait),
                        timeout=timeout,
                    )
                )
            except Exception:
                logger.debug("Send-to-agent: turn resolution failed", exc_info=True)
                response_payload.update({"turn_id": None, "turn_pending": True, "after_row_id": after_row_id})
            # Stateless reply handle: GET /api/agent-conversation-audit/replies/{reply_id}?wait=N (token-gated).
            from distr.gui.web.routes.api_audit import make_reply_id

            response_payload["reply_id"] = make_reply_id(chat_id, after_row_id, agent_message)
            response_payload["reply_url"] = f"/api/agent-conversation-audit/replies/{response_payload['reply_id']}"
            return JSONResponse(response_payload)
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Send to agent failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chats/{chat_id}/turns/{turn_id}/steer", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/turns/{turn_id}/steer", summary="Steer agent conversation turn")
    async def steer_chat_turn(chat_id: int, turn_id: int, request_data: SteerTurnRequest):
        """Persist guidance now and route delegated work through its live steer path."""
        guidance = (request_data.message or "").strip()
        if not guidance:
            raise HTTPException(status_code=400, detail="Steering guidance is required")
        with get_session() as session:
            chat = session.query(Chat).filter(Chat.id == chat_id).first()
            if not chat:
                raise HTTPException(status_code=404, detail="Conversation not found")
            _reject_development_lifecycle(session, chat)
        from distr.core.chat_turns import get_turns, steer_turn

        state = get_turns(chat_id)
        active = state.get("active_turn")
        if not active or int(active.get("turn_id") or 0) != int(turn_id):
            raise HTTPException(status_code=409, detail="That turn is no longer active")
        event = steer_turn(chat_id, turn_id, guidance)
        if event is None:
            raise HTTPException(status_code=404, detail="Chat turn not found")

        delegated: Optional[Dict[str, Any]] = None
        # A workflow projected into this turn exposes its run id in event
        # metadata. Route through the existing harness steering contract when
        # available; otherwise the conversational provider consumes the durable
        # steer at its next tool/synthesis boundary.
        for prior in reversed(active.get("events") or []):
            metadata = prior.get("metadata") if isinstance(prior, dict) else None
            run_id = (metadata or {}).get("run_id") if isinstance(metadata, dict) else None
            if run_id is None:
                continue
            try:
                from distr.core.workflow.service import apply_run_harness_steer

                delegated = apply_run_harness_steer(
                    int(run_id), guidance, source="chat_turn"
                )
            except Exception as exc:
                delegated = {"error": str(exc), "delivered": False}
            break
        return JSONResponse({"accepted": True, "event": event, "delegated": delegated})

    @router.post("/chats/restore-speaker", include_in_schema=False)
    @router.post("/agent-conversations/restore-speaker", summary="Restore speaker")
    async def restore_speaker():
        """Re-enable agent TTS after a web message sent with speaker off."""
        try:
            from distr.core.signals import signal_manager

            signal_manager.set_speaker_enabled.emit(True)
            return JSONResponse({"ok": True})
        except Exception as e:
            logger.warning("Restore speaker failed: %s", e)
            return JSONResponse({"ok": False})

    @router.post("/tts/stop")
    async def stop_tts():
        """Silence the agent when there is no chat to cancel against.

        The About window reads its copy aloud with no active chat, so the chat
        cancel route was unreachable and Stop did nothing there.
        """
        try:
            from distr.core.signals import signal_manager

            signal_manager.interrupt_tts.emit()
        except Exception as e:
            logger.debug("Stop TTS: interrupt_tts emit failed: %s", e)
        return JSONResponse({"ok": True})

    @router.post("/chats/{chat_id}/cancel", include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/cancel", summary="Cancel stream")
    async def cancel_stream(chat_id: int, turn_id: int | None = None):
        """Cancel the active turn belonging to this conversation."""
        with get_session() as session:
            chat = session.query(Chat).filter(Chat.id == chat_id).first()
            if not chat:
                raise HTTPException(status_code=404, detail="Conversation not found")
            _reject_development_lifecycle(session, chat)
        try:
            from distr.core.chat_turns import latest_active_turn_id, terminal_turn
            from distr.core.signals import signal_manager

            active_turn_id = latest_active_turn_id(chat_id)
            if active_turn_id is not None and (turn_id is None or active_turn_id == turn_id):
                event = terminal_turn(
                    chat_id,
                    "turn_cancelled",
                    turn_id=active_turn_id,
                    summary="Stopped by the user.",
                )
                if event and event["event_type"] == "turn_cancelled":
                    signal_manager.chat_cancel_requested.emit(event["chat_id"], active_turn_id)
        except Exception:
            logger.debug("Could not request chat turn cancellation", exc_info=True)
        return JSONResponse({"message": "Cancel requested"})

    @router.post("/chats/tts/generate", include_in_schema=False)
    @router.post("/agent-conversations/tts/generate", summary="Generate tts")
    async def generate_tts(request_data: TTSGenerateRequest):
        """Generate TTS audio for the given text; returns WAV or MP3. Uses chat voice when chat_id given and provider/voice not provided."""
        try:
            from distr.core.audio.tts_handler import generate_tts_audio, wav_to_mp3
            from datetime import datetime

            provider = request_data.provider
            voice = request_data.voice
            if (provider is None or voice is None) and request_data.chat_id is not None:
                with get_session() as session:
                    chat = (
                        session.query(Chat)
                        .filter(Chat.id == request_data.chat_id)
                        .first()
                    )
                    if chat:
                        if provider is None and (chat.voice_provider or "").strip():
                            provider = (chat.voice_provider or "").strip()
                        if voice is None and (chat.voice_model or "").strip():
                            voice = (chat.voice_model or "").strip()
            out_path = await asyncio.to_thread(
                generate_tts_audio,
                request_data.text,
                provider,
                voice,
                request_data.speed or 1.0,
            )
            if not out_path or not Path(out_path).exists():
                raise HTTPException(status_code=500, detail="TTS generation failed")
            fmt = (request_data.format or "wav").strip().lower()
            if fmt == "mp3":
                timestamp_id = datetime.utcnow().strftime("%Y%m%d%H%M%S")
                mp3_path = Path(out_path).with_suffix(".mp3")
                await asyncio.to_thread(wav_to_mp3, out_path, str(mp3_path))
                if not mp3_path.exists():
                    raise HTTPException(status_code=500, detail="MP3 conversion failed")
                return FileResponse(
                    str(mp3_path),
                    media_type="audio/mpeg",
                    filename=f"tts_{timestamp_id}.mp3",
                )
            return FileResponse(out_path, media_type="audio/wav", filename="tts.wav")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid request")
        except Exception as e:
            logger.error("TTS generate error: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.post("/chats/{chat_id}/read-response", dependencies=[Depends(require_internal_token_dependency)], include_in_schema=False)
    @router.post("/agent-conversations/{chat_id}/read-response", dependencies=[Depends(require_internal_token_dependency)], summary="Read response")
    async def read_response(chat_id: int, request_data: ReadResponseRequest):
        """Rewrite an assistant reply for speech with the chat/oracle model and store it in the thread."""
        from distr.core import read_response as rr

        # Dedup: a reply that already has a spoken row returns it (no LLM call, no insert).
        if request_data.chat_row_id is not None:
            with get_session() as session:
                existing = rr.find_existing_spoken(session, chat_id, request_data.chat_row_id)
            if existing:
                return JSONResponse({"spoken_text": existing[1], "chat_row_id": existing[0], "existing": True})

        settings = load_settings_from_db()
        try:
            spoken, provider, model = await asyncio.to_thread(
                rr.generate_spoken_text, request_data.text, settings
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="Nothing to read")
        except Exception as e:
            logger.warning("Read response generation failed: %s", e)
            raise HTTPException(status_code=502, detail="Could not prepare the spoken version")
        with get_session() as session:
            chat = session.query(Chat).filter(Chat.id == chat_id).first()
            if not chat:
                raise HTTPException(status_code=404, detail="Conversation not found")
            # Race guard: another click may have stored one while the model ran.
            existing = rr.find_existing_spoken(session, chat_id, request_data.chat_row_id)
            if existing:
                return JSONResponse({"spoken_text": existing[1], "chat_row_id": existing[0], "provider": provider, "model": model, "existing": True})
            row_id = rr.store_spoken_message(
                session, chat_id, spoken,
                source_row_id=request_data.chat_row_id, provider=provider, model=model,
            )
        return JSONResponse({"spoken_text": spoken, "chat_row_id": row_id, "provider": provider, "model": model})

    @router.post("/chats/speak-spoken", dependencies=[Depends(require_internal_token_dependency)], include_in_schema=False)
    @router.post("/agent-conversations/speak-spoken", dependencies=[Depends(require_internal_token_dependency)], summary="Speak spoken")
    async def speak_spoken(request_data: SpeakSpokenRequest, request: Request):
        """User-clicked playback of a spoken response via the oracle's speak_text_directly path.

        Guarded on its own (not only by the /api middleware): localhost + internal token.
        """
        from distr.core import read_response as rr
        from distr.gui.web.security import require_internal_token_request

        if not request.client or request.client.host not in ("127.0.0.1", "::1", "localhost"):
            raise HTTPException(status_code=403, detail="Only localhost may trigger speech")
        require_internal_token_request(request)

        remote_streamed = False
        if bool(getattr(request_data, "remote_device", False)):
            # Phone read-aloud: stream to the remote app only — never the desktop.
            try:
                from distr.core.integrations.telegram.remote_tts_delivery import (
                    enqueue_remote_tts_delivery, is_remote_delivery_available,
                )
                from distr.core.kanban.ticket_workflow_engagement import _telegram_manager_from_app

                if is_remote_delivery_available(_telegram_manager_from_app()):
                    remote_streamed = bool(enqueue_remote_tts_delivery(
                        request_data.text,
                        data={"mode": "proactive", "source_command": "speak_spoken"},
                    ))
            except Exception:
                logger.warning("Remote speak-spoken delivery failed", exc_info=True)
            ok = remote_streamed
        else:
            try:
                ok = rr.speak_spoken_text(request_data.text)
            except Exception as e:
                logger.warning("Speak spoken response failed: %s", e)
                ok = False
        note_id = None
        if ok and request_data.chat_id is not None:
            # Oracle context note: mirror into the oracle's current chat (read-only lookup,
            # never changes routing). Deduplicated per source thread + reply.
            try:
                current = ChatService.get_current_chat_id()
                with get_session() as session:
                    note_id = rr.add_oracle_context_note(
                        session, request_data.chat_id, request_data.text,
                        source_row_id=request_data.source_row_id, current_chat_id=current,
                    )
            except Exception as e:
                logger.warning("Oracle context note failed: %s", e)
        return JSONResponse({"ok": bool(ok), "oracle_note_row_id": note_id, "remote_streamed": remote_streamed})

    @router.get("/models")
    async def get_models():
        """Default LLM for new chats = conversational LLM from Settings (Conversational area)."""
        try:
            settings = load_settings_from_db()
            provider = (settings.get("conversational_llm_provider") or "Ollama").strip()
            model = (settings.get("conversational_llm_model") or "").strip()
            return JSONResponse(
                {"provider": provider.lower() if provider else "ollama", "model": model}
            )
        except Exception as e:
            logger.error(f"Failed to get models: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @router.get("/voice-options")
    async def get_voice_options(provider: str):
        """Get available voice/model options for a TTS provider (kokoro, openai, elevenlabs)."""
        voices = []
        if provider == "kokoro":
            voices = [
                {"id": "af", "name": "af (Female, American)"},
                {"id": "af_bella", "name": "af_bella (Bella)"},
                {"id": "af_heart", "name": "af_heart (Heart)"},
                {"id": "af_nicole", "name": "af_nicole (Female, American)"},
                {"id": "af_sarah", "name": "af_sarah (Female, American)"},
                {"id": "af_sky", "name": "af_sky (Female, American)"},
                {"id": "am_adam", "name": "am_adam (Male, American)"},
                {"id": "am_michael", "name": "am_michael (Male, American)"},
                {"id": "bf_emma", "name": "bf_emma (Female, British)"},
                {"id": "bf_isabella", "name": "bf_isabella (Female, British)"},
                {"id": "bm_george", "name": "bm_george (Male, British)"},
                {"id": "bm_lewis", "name": "bm_lewis (Male, British)"},
            ]
        elif provider == "openai":
            voices = [
                {"id": "alloy", "name": "Alloy"},
                {"id": "echo", "name": "Echo"},
                {"id": "fable", "name": "Fable"},
                {"id": "onyx", "name": "Onyx"},
                {"id": "nova", "name": "Nova"},
                {"id": "shimmer", "name": "Shimmer"},
            ]
        elif provider == "elevenlabs":
            voices = [{"id": "default", "name": "Default Voice"}]
        return JSONResponse({"voices": voices})

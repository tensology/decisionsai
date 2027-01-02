"""Agent event handlers for Telegram transcription, delivery, and remote replies."""
import logging
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path


from distr.core.settings import load_settings_from_db, save_settings_to_db
from distr.core.integrations.telegram.response_format import (
    determine_response_format,
    load_response_format_settings,
)
from distr.core.human_engagement import (
    EngagementAttachment,
    EngagementIntent,
    HumanEngagementService,
    is_low_value_status_text,
    record_remote_reply_context,
)

logger = logging.getLogger(__name__)


def _prebuilt_voice_note_path(data) -> str | None:
    """Return an existing prebuilt voice-note audio path, if this event has one."""
    if not isinstance(data, dict) or not data.get("is_voice_note"):
        return None
    path = data.get("audio_file_path")
    if path and os.path.exists(str(path)):
        return str(path)
    return None


def _ack_send_to_telegram(data, *, ok: bool, message: str, message_id: str | int | None = None, file_path: str | None = None) -> None:
    """Record delivery success or failure for a waiting Telegram tool."""
    if not isinstance(data, dict):
        return
    ack_id = data.get("ack_id")
    if not ack_id:
        return
    try:
        from distr.core.actions.ipc_ack import write_ack

        payload = {"ok": bool(ok), "message": str(message or "")}
        if message_id not in (None, ""):
            payload["message_id"] = str(message_id)
        if file_path:
            payload["file_path"] = str(file_path)
        write_ack(str(ack_id), payload)
    except Exception:
        logger.debug("[Telegram] Failed writing delivery ack", exc_info=True)


def _telegram_delivery_message_id(manager) -> str:
    """Best-effort Telegram message id from the manager after a send."""
    if manager is None:
        return ""
    for attr in ("last_sent_message_id", "last_telegram_message_id", "_last_sent_message_id"):
        value = getattr(manager, attr, None)
        if value not in (None, ""):
            return str(value)
    return ""


class EventsTelegramMixin:
    # ------------------------------------------------------------------
    # Telegram transcription
    # ------------------------------------------------------------------

    def _evt_telegram_transcription(self, data):
        request_id = data.get('request_id')
        success = data.get('success', False)
        transcript = data.get('transcript')
        error = data.get('error')
        input_type = data.get('input_type', 'voice')
        request_id_str = str(request_id or "")

        # Generic in-app STT callbacks (e.g., WhatsApp/media transcription via agent STT service).
        if hasattr(self, '_pending_stt_callbacks'):
            cb = self._pending_stt_callbacks.pop(request_id, None)
            if cb:
                result_event, result_holder = cb
                result_holder['transcript'] = transcript if success else None
                result_holder['error'] = error
                result_event.set()
                return

        # Check if this is a pending remote UI voice transcription
        if hasattr(self, 'telegram_manager') and self.telegram_manager:
            if hasattr(self.telegram_manager, '_pending_voice_callbacks'):
                cb = self.telegram_manager._pending_voice_callbacks.pop(request_id, None)
                if cb:
                    result_event, result_holder = cb
                    result_holder['transcript'] = transcript if success else None
                    result_holder['error'] = error
                    result_event.set()
                    return  # Don't process as normal Telegram transcription

        # Non-Telegram STT flows (e.g., WhatsApp/media helper transcription) use
        # file_stt_* request IDs. If their callback already timed out/cleared,
        # the late result must not be routed into Telegram agent input.
        if request_id_str.startswith("file_stt_"):
            logger.info(
                "[EVENT QUEUE] ⏭️ Ignoring stale non-Telegram transcription result "
                "(request_id: %s, success=%s)",
                request_id,
                success,
            )
            return

        if success and transcript:
            logger.info("[EVENT QUEUE] ✅ Telegram voice transcription successful (request_id: %s): '%s'", request_id, transcript[:200])
            try:
                threading.current_thread().telegram_request = True
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    try:
                        from distr.core.workflow.interactions import (
                            handle_telegram_workflow_reply,
                            workflow_reply_message,
                        )

                        telegram_chat_id = getattr(self.telegram_manager, "telegram_user_id", None)
                        workflow_reply = handle_telegram_workflow_reply(
                            str(transcript),
                            chat_id=telegram_chat_id,
                            resolver_id=str(telegram_chat_id or ""),
                            source="telegram_voice",
                            background=True,
                        )
                        if workflow_reply:
                            self.telegram_manager._stop_typing_loop()
                            if not workflow_reply.get("idempotent"):
                                self.telegram_manager.send_to_telegram(
                                    workflow_reply_message(workflow_reply, voice=True)
                                )
                            return
                    except Exception:
                        logger.exception("[Telegram] Voice workflow interaction routing failed")
                    try:
                        from distr.core.integrations.telegram.telegram_reflex import try_handle_reflex

                        reflex = try_handle_reflex(str(transcript))
                        if reflex.handled:
                            self.telegram_manager._stop_typing_loop()
                            self.telegram_manager.send_to_telegram(
                                text=reflex.text,
                                audio_file_path=reflex.audio_file_path,
                                screenshot_path=reflex.screenshot_path,
                                document_path=reflex.document_path,
                                reply_markup=reflex.reply_markup,
                            )
                            return
                    except Exception:
                        logger.debug("[Telegram] Voice reflex fast-path skipped", exc_info=True)
                # Route through the batch buffer so input_type="voice" is
                # propagated to _flush_telegram_batch → _current_input_type,
                # which downstream consumers read to decide text vs voice response.
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._enqueue_telegram_batch(
                        str(transcript),
                        input_type=input_type,
                        source_message_id=data.get('source_message_id'),
                    )
                else:
                    # Same agent path as batched Telegram; no thread id when manager absent (no mapping persist).
                    from distr.core.integrations.bus import get_integration_message_bus

                    get_integration_message_bus().deliver_telegram_user_input(
                        text=str(transcript),
                        image_path=None,
                        telegram_chat_id=None,
                        speak=None,
                        input_type=input_type,
                    )
                logger.info("[EVENT QUEUE] 📤 Forwarded Telegram voice transcription to agent (input_type=%s): '%s'", input_type, transcript[:100])
            except Exception as e:
                logger.error("[EVENT QUEUE] ❌ Failed to forward Telegram transcription to agent: %s", e, exc_info=True)
                try:
                    if hasattr(self, 'telegram_manager') and self.telegram_manager:
                        self.telegram_manager._stop_typing_loop()
                        self.telegram_manager.send_to_telegram(
                            "⚠️ I transcribed that voice note, but couldn't hand it to the agent. Please try once more."
                        )
                except Exception as notify_error:
                    logger.error(
                        "[EVENT QUEUE] ❌ Failed to notify Telegram transcription handoff failure: %s",
                        notify_error,
                        exc_info=True,
                    )
        else:
            logger.warning("[EVENT QUEUE] ❌ Telegram voice transcription failed (request_id: %s): %s", request_id, error)
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._stop_typing_loop()
                    self.telegram_manager.send_to_telegram(
                        "⚠️ I couldn't transcribe that voice note. Please try resending it or send it as text."
                    )
            except Exception as e:
                logger.error("[EVENT QUEUE] ❌ Failed to notify Telegram transcription failure: %s", e, exc_info=True)

    # ------------------------------------------------------------------
    # send_to_telegram  (the largest single handler)
    # ------------------------------------------------------------------

    def _evt_send_to_telegram(self, data):
        from distr.core.agent.services.tts.outbound_voice import is_voice_delivery_provider

        text = data.get('text', '')
        is_done = data.get('is_done', False)
        provider = data.get('provider', '')
        analyzed_image_path = data.get('analyzed_image_path')
        text_preview = str(text or "")[:50]

        logger.info(f"[EVENT QUEUE] Received send_to_telegram event: text='{text_preview}...', is_done={is_done}, provider={provider}, analyzed_image={analyzed_image_path}")

        has_telegram_manager = hasattr(self, 'telegram_manager')
        telegram_connected = has_telegram_manager and self.telegram_manager.is_connected() if has_telegram_manager else False

        remote_ctx = None
        if has_telegram_manager and self.telegram_manager:
            from distr.core.integrations.telegram.remote_tts_delivery import (
                resolve_remote_delivery_context,
            )
            # Peek only: the remote worker consumes the context once delivery succeeds.
            remote_ctx = resolve_remote_delivery_context(
                self.telegram_manager,
                data,
                consume_pending=False,
            )

        # Explicit Telegram voice notes already have audio. Empty caption text
        # must not send them down the remote-app path, which drops empty text.
        explicit_voice_note = bool(_prebuilt_voice_note_path(data))
        force_telegram = bool(data.get("force_telegram_delivery")) or explicit_voice_note
        explicit_text_notification = bool(
            data.get("explicit_notification_intent") and str(text or "").strip()
        )
        origin_surface = str(data.get("origin_surface") or "").strip().lower()
        voice_supported = is_voice_delivery_provider(provider)
        remote_text_only = origin_surface == "remote" and bool(str(text or "").strip()) and not voice_supported
        telegram_delivery_allowed = (
            force_telegram or origin_surface in {"", "telegram"}
        )
        telegram_chat_voice_reply = (
            str(data.get("input_type") or "").strip().lower() == "voice"
            and origin_surface != "remote"
        )
        if (
            remote_ctx
            and origin_surface in {"", "remote"}
            and (voice_supported or remote_text_only)
            and has_telegram_manager
            and not force_telegram
            and not telegram_chat_voice_reply
        ):
            # A remote-app reply goes to the remote app even while the relay
            # reconnects; the worker waits and retries instead of dropping it.
            app_ref = self

            def send_to_remote_thread():
                try:
                    app_ref._send_to_remote_worker({**data, "remote_text_only": True} if remote_text_only else data, remote_ctx)
                except Exception as e:
                    logger.error(f"Error in send_to_remote thread: {e}", exc_info=True)
                    _ack_send_to_telegram(data, ok=False, message=f"Remote delivery failed: {e}")

            threading.Thread(target=send_to_remote_thread, daemon=True, name="SendToRemoteApp").start()
            return
        if remote_ctx and not data.get("explicit_notification_intent") and not explicit_voice_note:
            # Not delivered to the remote app: release its context as before.
            from distr.core.integrations.telegram.remote_tts_delivery import consume_remote_context

            consume_remote_context(self.telegram_manager, remote_ctx.get("request_id"))
        if (
            telegram_delivery_allowed
            and (
                voice_supported
                or data.get('input_type') == 'text'
                or explicit_text_notification
                or explicit_voice_note
            )
            and has_telegram_manager
        ):
            # Capture self reference for thread
            if not telegram_connected:
                logger.warning("[EVENT QUEUE] Telegram not connected; queuing outbound response for reconnect")
            app_ref = self

            def send_to_telegram_thread():
                try:
                    app_ref._send_to_telegram_worker(data)
                except Exception as e:
                    logger.error(f"Error in send_to_telegram thread: {e}", exc_info=True)
                    _ack_send_to_telegram(data, ok=False, message=f"Telegram delivery failed: {e}")

            threading.Thread(target=send_to_telegram_thread, daemon=True, name="SendToTelegram").start()
        else:
            if data.get('input_type') == 'text' and not has_telegram_manager:
                logger.warning("[EVENT QUEUE] ⚠️ Ignoring plain-text send_to_telegram (Telegram manager not available)")
                _ack_send_to_telegram(data, ok=False, message="Telegram manager not available")
            elif (
                not voice_supported
                and data.get('input_type') != 'text'
                and not explicit_text_notification
                and not explicit_voice_note
            ):
                logger.warning(f"[EVENT QUEUE] ⚠️ Ignoring send_to_telegram (provider={provider}, not a voice provider)")
                _ack_send_to_telegram(data, ok=False, message=f"Provider {provider!r} cannot deliver this Telegram payload")
            elif not has_telegram_manager:
                logger.warning("[EVENT QUEUE] ⚠️ Ignoring send_to_telegram (Telegram manager not available)")
                _ack_send_to_telegram(data, ok=False, message="Telegram manager not available")
            elif not telegram_connected:
                logger.warning(f"[EVENT QUEUE] ⚠️ Telegram unavailable for send_to_telegram (manager exists: {has_telegram_manager})")
                _ack_send_to_telegram(data, ok=False, message="Telegram is not connected")
            else:
                _ack_send_to_telegram(data, ok=False, message="Telegram delivery was not started")

    def _evt_send_to_remote(self, data):
        """Deliver proactive or routed notifications to the remote web app with Ogg TTS."""
        from distr.core.agent.services.tts.outbound_voice import (
            is_voice_delivery_provider,
            voice_delivery_provider_for_event,
        )

        if not data.get("_turn_gate_released") and data.get("speech_source") != "user_requested":
            from distr.core.speech_turn_gate import submit_background
            submit_background(self, {**data, "speech_source": data.get("speech_source") or "background:remote_notification"})
            return
        text = (data.get("text") or "").strip()
        provider = (data.get("provider") or voice_delivery_provider_for_event()).strip()
        if not text:
            return
        if not is_voice_delivery_provider(provider):
            logger.warning("[EVENT QUEUE] Ignoring send_to_remote (provider=%s)", provider)
            return
        if not hasattr(self, "telegram_manager") or not self.telegram_manager:
            logger.warning("[EVENT QUEUE] Ignoring send_to_remote (Telegram manager not available)")
            return
        # No relay-connected gate here: the remote worker waits out reconnects.

        from distr.core.integrations.telegram.remote_tts_delivery import (
            is_remote_delivery_available,
            resolve_remote_delivery_context,
        )

        if not is_remote_delivery_available(self.telegram_manager):
            logger.info("[EVENT QUEUE] Remote delivery unavailable; falling back to Telegram worker")
            if not str(data.get("speech_source") or "").startswith("background:"):
                self._evt_send_to_telegram({**data, "provider": provider})
            return

        remote_ctx = resolve_remote_delivery_context(
            self.telegram_manager,
            data,
            consume_pending=False,
        )
        if not remote_ctx:
            if not str(data.get("speech_source") or "").startswith("background:"):
                self._evt_send_to_telegram({**data, "provider": provider})
            return

        app_ref = self

        def send_to_remote_thread():
            try:
                app_ref._send_to_remote_worker(data, remote_ctx)
            except Exception as exc:
                logger.error("Error in send_to_remote thread: %s", exc, exc_info=True)

        threading.Thread(target=send_to_remote_thread, daemon=True, name="SendToRemoteProactive").start()

    def _consume_remote_response_context(self):
        """Get and clear one pending remote-app response context, if present."""
        try:
            if not hasattr(self, 'telegram_manager') or not self.telegram_manager:
                return None

            ctx = getattr(self.telegram_manager, '_pending_remote_agent_response', None)
            if not ctx:
                return None

            created_at = float(ctx.get("created_at", 0) or 0)
            age_s = time.time() - created_at if created_at else 0
            if created_at and age_s > 180:
                logger.warning(
                    "[REMOTE TTS] Dropping stale remote context: request_id=%s age=%.1fs",
                    ctx.get("request_id"),
                    age_s,
                )
                setattr(self.telegram_manager, '_pending_remote_agent_response', None)
                return None

            setattr(self.telegram_manager, '_pending_remote_agent_response', None)
            logger.info(
                "[REMOTE TTS] Consumed remote context: request_id=%s source=%s mode=%s",
                ctx.get("request_id"),
                ctx.get("source_command"),
                ctx.get("mode"),
            )
            return ctx
        except Exception:
            logger.exception("[REMOTE TTS] Failed consuming remote context")
            return None

    def _send_to_remote_worker(self, data, remote_ctx):
        """Build and send a remote-app assistant response payload plus Ogg audio stream."""
        from distr.core.integrations.telegram.remote_tts_delivery import deliver_remote_tts

        text = (data.get('text') or '').strip()
        if not text:
            if _prebuilt_voice_note_path(data):
                logger.info(
                    "[REMOTE TTS] Empty-text voice note with prebuilt audio; delivering to Telegram (request_id=%s)",
                    remote_ctx.get("request_id"),
                )
                return self._send_to_telegram_worker(data)
            logger.warning(
                "[REMOTE TTS] Empty assistant text for remote response (request_id=%s)",
                remote_ctx.get("request_id"),
            )
            _ack_send_to_telegram(data, ok=False, message="Empty assistant text for remote response")
            return False

        from distr.core.integrations.telegram.remote_tts_delivery import deliver_remote_with_retry

        self._record_remote_reply_context(data, text, channel="remote")
        delivered = deliver_remote_with_retry(
            self.telegram_manager,
            lambda: deliver_remote_tts(
                self.telegram_manager,
                text,
                remote_ctx,
                generate_tts=self._telegram_generate_tts,
                convert_wav_to_ogg=self._convert_wav_to_ogg,
                cleanup_files=self._telegram_cleanup_temp_files,
                send_text_first=True,
                open_pcm_stream=self._remote_open_pcm_stream,
                include_audio=not data.get("remote_text_only", False),
            ),
            str(remote_ctx.get("request_id") or ""),
        )
        _ack_send_to_telegram(
            data,
            ok=bool(delivered),
            message="Remote delivery succeeded" if delivered else "Remote delivery failed",
        )
        return bool(delivered)

    @staticmethod
    def _remote_open_pcm_stream(spoken_text: str):
        """Open a live PCM stream for the active voice (None when streaming is off)."""
        from distr.core.agent.services.tts.remote_stream import open_current_voice_pcm_stream

        return open_current_voice_pcm_stream(spoken_text)

    def _record_remote_reply_context(self, data: dict, outbound_text: str, *, channel: str) -> None:
        try:
            thread_id = None
            if data.get("thread_id"):
                thread_id = str(data.get("thread_id"))
            elif data.get("chat_id"):
                thread_id = str(data.get("chat_id"))
            else:
                if hasattr(self, "telegram_manager") and self.telegram_manager:
                    try:
                        from distr.core.integrations.bus import get_integration_message_bus

                        current_chat_id = self._integration_reply_chat_id()
                        if current_chat_id:
                            thread_id = get_integration_message_bus().resolve_thread_id_for_chat(
                                "telegram",
                                int(current_chat_id),
                            )
                    except Exception:
                        thread_id = None
                if not thread_id and hasattr(self, "telegram_manager") and self.telegram_manager:
                    telegram_user_id = getattr(self.telegram_manager, "telegram_user_id", None)
                    if telegram_user_id:
                        try:
                            thread_id = str(int(telegram_user_id))
                        except (TypeError, ValueError):
                            thread_id = str(telegram_user_id)

            record_remote_reply_context(
                platform="telegram",
                channel=channel,
                thread_id=thread_id,
                workflow_id=data.get("workflow_id"),
                run_id=data.get("run_id"),
                step_id=data.get("step_id"),
                ticket_id=data.get("ticket_id"),
                board_id=data.get("board_id"),
                project_id=data.get("project_id"),
                execution_session_id=data.get("execution_session_id"),
                ticket_title=str(data.get("ticket_title") or data.get("engagement_ticket_title") or ""),
                workflow_title=str(data.get("workflow_title") or data.get("engagement_workflow_title") or ""),
                step_title=str(data.get("step_title") or data.get("engagement_step_title") or ""),
                state_fingerprint=str(data.get("state_fingerprint") or data.get("engagement_state_fingerprint") or ""),
                outbound_text=outbound_text or str(data.get("text") or data.get("voice_note_message") or ""),
                metadata={
                    "engagement_kind": data.get("engagement_kind"),
                    "engagement_source": data.get("engagement_source"),
                    "engagement_priority": data.get("engagement_priority"),
                    "requires_response": bool(data.get("requires_response")),
                    "engagement_goal_hint": data.get("engagement_goal_hint"),
                    "input_type": data.get("input_type"),
                    "provider": data.get("provider"),
                    "thread_id": thread_id,
                },
            )
        except Exception:
            logger.debug("[Telegram] Failed to record remote reply context", exc_info=True)

    def _integration_reply_chat_id(self):
        """Internal chat id for routing connector replies (Discord / Slack)."""
        cm = getattr(self, "chat_manager", None)
        if cm is not None:
            try:
                cid = cm.get_current_chat()
                if cid is not None:
                    return int(cid)
            except Exception:
                logger.debug(
                    "integration reply: chat_manager.get_current_chat failed",
                    exc_info=True,
                )
        try:
            settings = load_settings_from_db()
            raw = settings.get("agent_current_chat_id")
            return int(raw) if raw is not None else None
        except Exception:
            return None

    def _try_route_integration_text_reply(self, text_to_send, data: dict) -> bool:
        """If this chat maps to Discord or Slack, enqueue text and skip Telegram."""
        from distr.core.agent.services.tts.outbound_voice import is_voice_delivery_provider

        if not text_to_send or not str(text_to_send).strip():
            return False
        provider = (data.get("provider") or "").strip()
        if not is_voice_delivery_provider(provider):
            return False
        chat_id = self._integration_reply_chat_id()
        if chat_id is None:
            return False

        from distr.core.integrations.bus import get_integration_message_bus
        from distr.core.integrations.outbound_state import get_discord_outbound_queue, get_slack_outbound_queue

        bus = get_integration_message_bus()
        body = str(text_to_send).strip()
        if len(body) > 40000:
            body = body[:40000]

        for platform, qgetter in (
            ("discord", get_discord_outbound_queue),
            ("slack", get_slack_outbound_queue),
        ):
            tid = bus.resolve_thread_id_for_chat(platform, chat_id)
            if not tid:
                continue
            q = qgetter()
            ok = q.push({"channel_id": tid, "text": body})
            if ok:
                logger.info(
                    "[INTEGRATION] Routed assistant text to %s thread=%s chat_id=%s",
                    platform,
                    tid,
                    chat_id,
                )
                return True
            logger.warning(
                "[INTEGRATION] %s outbound queue full — falling through to Telegram",
                platform,
            )
        return False

    # ---- worker (runs in thread) ----

    def _send_to_telegram_worker(self, data):
        """Heavy lifting for send_to_telegram — runs in a background thread."""
        if data.get("reply_markup"):
            # Telegram relay/media delivery can legally accept a keyboard on a
            # voice payload, but clients and relay versions do not render that
            # combination consistently. An actionable prompt must therefore be
            # a visible text message with its controls; TTS must never replace
            # the exact question or make its buttons disappear.
            data = dict(data)
            data["input_type"] = "text"
            data["allow_voice"] = False
        # Inject input_type from telegram_manager if not already in event data.
        # The LLM service / TTS emitters don't have access to the manager, so
        # the event dict may arrive without input_type.  We read it here once
        # before any downstream logic needs it.
        if 'input_type' not in data:
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    data['input_type'] = getattr(
                        self.telegram_manager, '_current_input_type', 'voice'
                    )
            except Exception:
                pass  # leave default in _telegram_prepare_llm_response

        text = data.get('text', '')
        is_done = data.get('is_done', False)
        analyzed_image_path = data.get('analyzed_image_path')
        audio_path_from_event = data.get('audio_file_path')
        screenshot_path_from_event = data.get('screenshot_path')
        policy_text = (text or data.get('voice_note_message') or '').strip()
        if policy_text and not data.get('bypass_engagement_policy'):
            low_value_status = is_low_value_status_text(policy_text)
            is_remote_link = "/api/remote/" in policy_text
            explicit_notification_intent = bool(
                data.get('explicit_notification_intent')
                or data.get('explicit_user_request')
                or data.get('notify_user')
                or data.get('requires_response')
                or data.get('engagement_priority') in ('high', 'urgent')
                or is_remote_link
            )
            engagement_kind = (
                data.get('engagement_kind')
                or ('remote_link' if is_remote_link else None)
                or ('status_update' if low_value_status else 'telegram_response')
            )
            if low_value_status and not explicit_notification_intent:
                engagement_kind = 'status_update'
            state_fingerprint = (
                data.get('state_fingerprint')
                or data.get('engagement_state_fingerprint')
                or self._telegram_engagement_state_fingerprint(policy_text)
            )
            decision = HumanEngagementService(
                telegram_manager=getattr(self, 'telegram_manager', None),
            ).decide(EngagementIntent(
                source=data.get('engagement_source') or 'app_events',
                surface='telegram',
                kind=engagement_kind,
                priority=data.get('engagement_priority') or ('low' if low_value_status else 'normal'),
                subject_type=data.get('engagement_subject_type') or ('status' if low_value_status else 'telegram_response'),
                subject_id=str(
                    data.get('engagement_subject_id')
                    or data.get('run_id')
                    or data.get('workflow_id')
                    or data.get('chat_id')
                    or 'telegram'
                ),
                state_fingerprint=str(state_fingerprint),
                body=policy_text,
                voice_body=policy_text,
                requires_response=bool(data.get('requires_response')),
                explicit_notification_intent=explicit_notification_intent,
                allow_voice=bool(data.get('allow_voice', True)) and not low_value_status and not is_remote_link,
                workflow_id=data.get('workflow_id'),
                run_id=data.get('run_id'),
                step_id=data.get('step_id'),
                project_id=data.get('project_id'),
                execution_session_id=data.get('execution_session_id'),
                thread_id=str(data.get('thread_id') or data.get('chat_id') or ''),
            ))
            if not decision.should_send:
                logger.info("[Telegram] Engagement policy suppressed send_to_telegram: %s", decision.suppress_reason)
                self._telegram_cleanup_temp_files(
                    Path(audio_path_from_event) if audio_path_from_event and os.path.exists(audio_path_from_event) else None,
                    Path(screenshot_path_from_event) if screenshot_path_from_event and os.path.exists(screenshot_path_from_event) else None,
                    analyzed_image_path,
                )
                _ack_send_to_telegram(
                    data,
                    ok=False,
                    message=f"Engagement policy suppressed delivery: {decision.suppress_reason}",
                )
                return False
            if decision.format == 'text' and decision.final_text:
                text = decision.final_text
                data['input_type'] = 'text'
            elif decision.final_voice_text:
                text = decision.final_voice_text

        audio_file = None
        screenshot_file = None
        text_to_send = None

        # Pre-existing audio from event
        if audio_path_from_event and os.path.exists(audio_path_from_event):
            audio_file = Path(audio_path_from_event)
            logger.info(f"[Telegram] 🎵 Using audio_path from event: {audio_path_from_event}")
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._start_typing_loop("record_voice")
            except Exception:
                pass

        # Pre-existing screenshot from event
        if screenshot_path_from_event and os.path.exists(screenshot_path_from_event):
            screenshot_file = Path(screenshot_path_from_event)
            logger.info(f"[Telegram] 📸 Using screenshot_path from event (tool file): {screenshot_path_from_event}")

        if is_done:
            text_to_send, audio_file, screenshot_file = self._telegram_prepare_done_response(
                data, text, audio_file, screenshot_file, audio_path_from_event,
                screenshot_path_from_event, analyzed_image_path,
            )
        else:
            text_to_send, audio_file, screenshot_file = self._telegram_prepare_llm_response(
                data, text, audio_file, screenshot_file, audio_path_from_event,
                screenshot_path_from_event, analyzed_image_path,
            )

        # Send to Telegram
        if hasattr(self, 'telegram_manager'):
            # Convert WAV to OGG Opus for Telegram (native voice note format, ~95% smaller)
            if audio_file and audio_file.exists() and str(audio_file).endswith('.wav'):
                audio_file = self._convert_wav_to_ogg(audio_file)

            if audio_file:
                logger.info(f"[Telegram] 🎵 Sending with audio_file: {audio_file} (exists: {audio_file.exists() if audio_file else False})")
            if screenshot_file:
                logger.info(f"[Telegram] 📤 Sending with screenshot_file: {screenshot_file} (exists: {screenshot_file.exists() if screenshot_file else False})")
            if not audio_file and not screenshot_file:
                logger.debug("[Telegram] No audio_file or screenshot_file; sending text-only response")

            if text_to_send and self._try_route_integration_text_reply(text_to_send, data):
                self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
                _ack_send_to_telegram(data, ok=True, message="Routed text reply to the mapped integration")
                return True

            audio_path = str(audio_file) if audio_file and audio_file.exists() else None
            screenshot_path = str(screenshot_file) if screenshot_file and screenshot_file.exists() else None
            if not text_to_send and not audio_path and not screenshot_path:
                logger.info("[Telegram] Nothing to send after response preparation; skipping empty Telegram payload")
                self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
                _ack_send_to_telegram(data, ok=False, message="Nothing to send after response preparation")
                return False
            if data.get("is_voice_note") and not audio_path:
                logger.warning("[Telegram] Voice note audio was missing at delivery time")
                self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
                _ack_send_to_telegram(data, ok=False, message="Voice note audio file was missing at delivery time")
                return False

            ack_id = str(data.get("ack_id") or "").strip()
            sent = self.telegram_manager.send_to_telegram(
                text=text_to_send,
                audio_file_path=audio_path,
                screenshot_path=screenshot_path,
                reply_markup=data.get("reply_markup"),
                interaction_token=data.get("interaction_token") or (f"ack:{ack_id}" if ack_id else None),
            )
            delivered = sent is not False
            message_id = _telegram_delivery_message_id(self.telegram_manager)
            if delivered:
                self._record_telegram_direct_intake_response(
                    text_to_send or data.get("text") or data.get("voice_note_message") or ""
                )
                self._record_remote_reply_context(
                    data,
                    text_to_send or data.get("text") or data.get("voice_note_message") or "",
                    channel="telegram",
                )
            else:
                logger.warning("[Telegram] Outbound send_to_telegram was rejected")

            # Cleanup temp files
            self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
            _ack_send_to_telegram(
                data,
                ok=delivered,
                message="Telegram delivery succeeded" if delivered else "Telegram rejected the outbound payload",
                message_id=message_id or None,
            )
            return delivered

        # Cleanup temp files
        self._telegram_cleanup_temp_files(audio_file, screenshot_file, analyzed_image_path)
        _ack_send_to_telegram(data, ok=False, message="Telegram manager not available")
        return False

    def _record_telegram_direct_intake_response(self, outbound_text: str) -> bool:
        """Close the durable intake loop for a normal Telegram agent answer."""
        manager = getattr(self, "telegram_manager", None)
        if manager is None:
            return False
        intake_uid = str(getattr(manager, "_pending_work_intake_uid", "") or "").strip()
        thread_id = str(getattr(manager, "_pending_work_intake_thread_id", "") or "").strip()
        response = str(outbound_text or "").strip()
        if not intake_uid or not thread_id or not response:
            return False
        try:
            from distr.core.work_intake import get_work_intake_service

            recorded = get_work_intake_service().record_direct_response(
                source="telegram",
                source_thread_id=thread_id,
                response_text=response,
                intake_uid=intake_uid,
            )
            if recorded:
                manager._pending_work_intake_uid = ""
                manager._pending_work_intake_thread_id = ""
            return bool(recorded)
        except Exception:
            logger.debug("[Telegram] Failed to persist direct intake response", exc_info=True)
            return False

    @staticmethod
    def _telegram_engagement_state_fingerprint(text: str) -> str:
        import hashlib
        import re

        clean = re.sub(r"\s+", " ", str(text or "").strip().lower())
        return hashlib.sha256(clean.encode("utf-8")).hexdigest()

    # ---- "Done" response preparation ----

    def _telegram_prepare_done_response(self, data, text, audio_file, screenshot_file,
                                         audio_path_from_event, screenshot_path_from_event,
                                         analyzed_image_path):
        """Prepare text + screenshot for a 'Done' / tool-completion response."""
        # Skip screenshot if explicitly requested (e.g. speak_on_desktop tool)
        explicit_artifact_intent = bool(
            data.get('explicit_artifact_intent')
            or data.get('explicit_user_request')
            or data.get('allow_artifacts')
        )
        skip_screenshot = data.get('skip_screenshot', False) or not explicit_artifact_intent

        # Voice notes don't need screenshots
        if audio_path_from_event and os.path.exists(audio_path_from_event):
            logger.info("[Telegram] 🎵 Voice note detected - skipping screenshot")
            screenshot_file = None
            skip_screenshot = True

        # Check if file was already sent
        file_already_sent = self._telegram_check_file_already_sent(screenshot_path_from_event)
        if file_already_sent:
            logger.info("[Telegram] ⏭️ Skipping 'Done' message - file already sent")
            return None, None, None  # signals caller to return early

        # Skip screenshot for voice notes
        if audio_path_from_event and os.path.exists(audio_path_from_event):
            screenshot_file = None

        text_to_send = text

        # Resolve screenshot (skip if flagged)
        if skip_screenshot:
            screenshot_file = None
        elif not screenshot_file and screenshot_path_from_event and os.path.exists(screenshot_path_from_event):
            screenshot_file = Path(screenshot_path_from_event)
        elif not screenshot_file and analyzed_image_path and os.path.exists(analyzed_image_path):
            screenshot_file = Path(analyzed_image_path)
        elif not screenshot_file and explicit_artifact_intent:
            screenshot_file = self._telegram_capture_screenshot()

        # Fallback screenshot for Done messages (skip if flagged)
        if not skip_screenshot and (not screenshot_file or not screenshot_file.exists()):
            logger.warning("[Telegram] ⚠️ 'Done' message but no screenshot - attempting fallback capture")
            screenshot_file = self._telegram_capture_screenshot_fallback()

        # Draw cursor marker (skip for generated images)
        if screenshot_file and screenshot_file.exists():
            self._telegram_draw_cursor_if_needed(screenshot_file)

        return text_to_send, audio_file, screenshot_file

    # ---- LLM response preparation ----

    def _telegram_prepare_llm_response(self, data, text, audio_file, screenshot_file,
                                        audio_path_from_event, screenshot_path_from_event,
                                        analyzed_image_path):
        """Prepare audio (voice note) or text for an LLM response."""
        # Read input_type from the event data dict (set by message handler)
        input_type = data.get('input_type', 'voice')

        if data.get('is_voice_note') and audio_file and audio_file.exists():
            logger.info("[Telegram] 🎵 Explicit voice-note event - preserving prebuilt audio")
            return None, audio_file, None

        # Load response format settings from the Settings_Store
        try:
            settings = load_settings_from_db()
            text_only_override, auto_match_mode = load_response_format_settings(settings)
        except Exception:
            # Fallback: auto_match_mode enabled (match input format)
            text_only_override, auto_match_mode = False, True

        response_format = determine_response_format(input_type, text_only_override, auto_match_mode)
        wants_text_response = response_format == "text"

        if wants_text_response:
            logger.info(f"[Telegram] 📝 Sending LLM response as TEXT (input_type={input_type}, text_only_override={text_only_override}, auto_match={auto_match_mode})")
            text_to_send = text
            audio_file = None
        else:
            logger.info(f"[Telegram] 🎤 Sending LLM response: audio only (input_type={input_type}, text_only_override={text_only_override}, auto_match={auto_match_mode})")
            text_to_send = None

        explicit_artifact_intent = bool(
            data.get('explicit_artifact_intent')
            or data.get('explicit_user_request')
            or data.get('allow_artifacts')
        )

        # Include analyzed image if available and explicitly requested
        if explicit_artifact_intent and not screenshot_file and analyzed_image_path and os.path.exists(analyzed_image_path):
            screenshot_file = Path(analyzed_image_path)
            logger.info(f"[Telegram] 📸 Including analyzed image with LLM response: {analyzed_image_path}")
            self._telegram_draw_cursor_if_needed(screenshot_file)
        elif explicit_artifact_intent and not screenshot_file and screenshot_path_from_event and os.path.exists(screenshot_path_from_event):
            screenshot_file = Path(screenshot_path_from_event)
        elif explicit_artifact_intent and not screenshot_file:
            # Fallback: capture a screenshot only when the agent performed a visual action
            # but no screenshot was stored (e.g. mouse_movement + smart_open without screenshot_analyzer)
            _ACTION_INDICATORS = (
                'moved', 'clicked', 'opened', 'double-clicked', 'right-clicked',
                'scrolled', 'dragged', 'typed', 'navigated', 'switched',
                'launched', 'closed', 'minimized', 'maximized',
            )
            text_lower = (text or '').lower()
            if any(w in text_lower for w in _ACTION_INDICATORS):
                fallback = self._telegram_capture_screenshot()
                if fallback and fallback.exists():
                    screenshot_file = fallback
                    logger.info(f"[Telegram] 📸 Attached action-result screenshot: {screenshot_file}")
                else:
                    logger.debug(f"[Telegram] No screenshot for action response (fallback capture failed)")
            else:
                logger.debug(f"[Telegram] 📝 Text-only response (no visual action detected)")

        # Check if file already sent — skip TTS generation
        file_already_sent = self._telegram_check_file_already_sent_full(screenshot_path_from_event)
        if file_already_sent:
            logger.info("[Telegram] ⏭️ File already sent - skipping TTS audio generation")
            audio_file = None
        elif text and text.strip() and not wants_text_response and audio_file is None:
            # Generate TTS audio
            try:
                if hasattr(self, 'telegram_manager') and self.telegram_manager:
                    self.telegram_manager._start_typing_loop("record_voice")
            except Exception:
                pass
            audio_file = self._telegram_generate_tts(text)
        else:
            if not text or not text.strip():
                logger.warning(f"[Telegram] ⚠️ No text provided for TTS generation")

        # Fallback: if voice mode produced no audio, send text instead of nothing.
        if not wants_text_response and audio_file is None and text and text.strip():
            logger.info("[Telegram] 🔄 Voice mode but no audio generated — falling back to text response")
            text_to_send = text

        return text_to_send, audio_file, screenshot_file

    # ---- Helpers ----

    def _telegram_check_file_already_sent(self, screenshot_path_from_event):
        """Check if a file was already sent to Telegram (for Done messages)."""
        file_already_sent = (screenshot_path_from_event and os.path.exists(screenshot_path_from_event))
        if not file_already_sent:
            try:
                from PySide6.QtWidgets import QApplication
                app = QApplication.instance()
                if app and hasattr(app, 'agent_session') and app.agent_session:
                    if hasattr(app.agent_session, 'llm_service') and app.agent_session.llm_service:
                        if hasattr(app.agent_session.llm_service, '_tts_service') and app.agent_session.llm_service._tts_service:
                            if hasattr(app.agent_session.llm_service._tts_service, '_telegram_file_sent'):
                                file_already_sent = app.agent_session.llm_service._tts_service._telegram_file_sent
            except Exception:
                pass
        return file_already_sent

    def _telegram_check_file_already_sent_full(self, screenshot_path_from_event):
        """Full check for file-already-sent (thread-local + TTS service + event path)."""
        file_from_tool = screenshot_path_from_event and os.path.exists(screenshot_path_from_event)
        thread_file_sent = hasattr(threading.current_thread(), 'telegram_file_sent') and threading.current_thread().telegram_file_sent
        tts_file_sent = False
        try:
            from PySide6.QtWidgets import QApplication
            app = QApplication.instance()
            if app and hasattr(app, 'agent_session') and app.agent_session:
                if hasattr(app.agent_session, 'llm_service') and app.agent_session.llm_service:
                    if hasattr(app.agent_session.llm_service, '_tts_service') and app.agent_session.llm_service._tts_service:
                        tts_file_sent = getattr(app.agent_session.llm_service._tts_service, '_telegram_file_sent', False)
        except Exception:
            pass
        return file_from_tool or thread_file_sent or tts_file_sent

    def _telegram_capture_screenshot(self):
        """Capture a screenshot of the screen where the mouse is."""
        try:
            from distr.core.agent.tools.vision.screenshot_analyzer import get_current_mouse_screen, capture_screenshot
            import platform
            import subprocess

            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            screenshot_file = temp_dir / f"telegram_screenshot_{timestamp}.png"

            screen = get_current_mouse_screen()
            if screen:
                try:
                    if platform.system() == "Darwin":
                        screen_geo = screen.geometry()
                        result = subprocess.run(
                            ['screencapture', '-x', '-R',
                             f"{screen_geo.left()},{screen_geo.top()},{screen_geo.width()},{screen_geo.height()}",
                             str(screenshot_file)],
                            capture_output=True, timeout=10,
                        )
                        if result.returncode == 0 and screenshot_file.exists():
                            logger.info(f"Captured screenshot: {screenshot_file} ({os.path.getsize(screenshot_file)} bytes)")
                            return screenshot_file
                        raise Exception("screencapture failed")
                    else:
                        pixmap = screen.grabWindow(0)
                        if pixmap and not pixmap.isNull() and pixmap.save(str(screenshot_file), 'PNG'):
                            logger.info(f"Captured screenshot: {screenshot_file} ({os.path.getsize(screenshot_file)} bytes)")
                            return screenshot_file
                        raise Exception("Failed to grab window")
                except Exception as e:
                    logger.warning(f"Failed to capture specific screen: {e}, falling back")
                    if capture_screenshot(str(screenshot_file), "full"):
                        return screenshot_file
            else:
                if capture_screenshot(str(screenshot_file), "full"):
                    return screenshot_file
        except Exception as e:
            logger.error(f"Failed to capture screenshot: {e}", exc_info=True)
        return None

    def _telegram_capture_screenshot_fallback(self):
        """Last-resort screenshot capture."""
        try:
            from distr.core.agent.tools.vision.screenshot_analyzer import capture_screenshot
            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            screenshot_file = temp_dir / f"telegram_screenshot_fallback_{timestamp}.png"
            if capture_screenshot(str(screenshot_file), "current_mouse_screen"):
                logger.info(f"[Telegram] ✅ Fallback screenshot captured: {screenshot_file}")
                return screenshot_file
            logger.error("[Telegram] ❌ Fallback screenshot capture also failed")
        except Exception as e:
            logger.error(f"[Telegram] ❌ Fallback screenshot capture error: {e}", exc_info=True)
        return None

    def _telegram_draw_cursor_if_needed(self, screenshot_file):
        """Draw cursor marker on screenshot unless it's a generated image."""
        is_generated = False
        try:
            from distr.core.agent.tools.vision.image_generator import ImageGeneratorTool
            if ImageGeneratorTool._last_generated_image and str(screenshot_file) == ImageGeneratorTool._last_generated_image:
                is_generated = True
        except Exception:
            pass
        if not is_generated and "generated_image" in str(screenshot_file):
            is_generated = True
        if is_generated:
            logger.info(f"[Telegram] 🎨 Skipping cursor marker for generated image: {screenshot_file}")
            return
        try:
            self._telegram_draw_cursor_marker(str(screenshot_file))
        except Exception as e:
            logger.warning(f"Failed to draw cursor marker: {e}")

    def _telegram_draw_cursor_marker(self, image_path: str) -> str:
        """Draw cursor.png at the current cursor position on the screenshot."""
        try:
            import pyautogui
        except ImportError:
            return image_path
        try:
            from PIL import Image
            from distr.core.paths import IMAGES_DIR

            cursor_img_path = os.path.join(IMAGES_DIR, "cursor.png")
            if not os.path.exists(cursor_img_path):
                return image_path

            cursor_x, cursor_y = pyautogui.position()

            from distr.core.agent.tools.vision.screenshot_analyzer import get_current_mouse_screen
            screen = get_current_mouse_screen()

            img = Image.open(image_path)
            if img.mode != 'RGBA':
                img = img.convert('RGBA')
            img_width, img_height = img.size

            scale_factor = 1.0
            if screen:
                geo = screen.geometry()
                rel_x = cursor_x - geo.left()
                rel_y = cursor_y - geo.top()
                if img_width != geo.width() or img_height != geo.height():
                    sx = img_width / geo.width()
                    sy = img_height / geo.height()
                    scale_factor = (sx + sy) / 2.0
                    rel_x = int(rel_x * sx)
                    rel_y = int(rel_y * sy)
            else:
                rel_x, rel_y = cursor_x, cursor_y

            rel_x = max(0, min(rel_x, img_width - 1))
            rel_y = max(0, min(rel_y, img_height - 1))

            cursor_img = Image.open(cursor_img_path)
            if cursor_img.mode != 'RGBA':
                cursor_img = cursor_img.convert('RGBA')
            if scale_factor != 1.0:
                cursor_img = cursor_img.resize(
                    (int(cursor_img.width * scale_factor), int(cursor_img.height * scale_factor)),
                    Image.Resampling.LANCZOS,
                )

            img.paste(cursor_img, (rel_x, rel_y), cursor_img)

            if image_path.lower().endswith('.png'):
                img.save(image_path)
            else:
                rgb = Image.new('RGB', img.size, (255, 255, 255))
                rgb.paste(img, mask=img.split()[3] if img.mode == 'RGBA' else None)
                rgb.save(image_path)

            logger.info(f"[Telegram] 🎯 Drew cursor marker at ({rel_x}, {rel_y}) on {image_path}")
            return image_path
        except Exception as e:
            logger.warning(f"Failed to draw cursor marker: {e}")
            return image_path

    def _telegram_resolve_voice_settings(self, settings: dict):
        """Resolve TTS provider and voice model from the current chat, falling back to global settings."""
        from distr.core.agent.services.tts.outbound_voice import resolve_outbound_voice_settings

        provider_id, voice_id, provider_label = resolve_outbound_voice_settings(settings)
        return provider_label, voice_id

    def _telegram_generate_tts(self, text: str):
        """Generate TTS audio file for Telegram voice note."""
        try:
            from distr.core.agent.constants import normalize_voice_provider
            from distr.core.agent.services.tts.registry import tts_registry

            settings = load_settings_from_db()
            tts_provider, voice_id = self._telegram_resolve_voice_settings(settings)
            temp_dir = Path(tempfile.gettempdir()) / "decisions_ai_telegram"
            temp_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")

            provider_id = normalize_voice_provider(tts_provider)
            # espeak/phonemizer can raise a line-count mismatch for multi-line
            # notification text even though spoken audio has no line semantics.
            # Normalising whitespace also keeps remote workflow updates compact.
            spoken_text = re.sub(r"\s+", " ", str(text or "")).strip()
            if not spoken_text:
                return None

            try:
                descriptor = tts_registry.get(provider_id)
            except KeyError:
                logger.warning(f"Unknown TTS provider: {tts_provider}")
                return None

            audio_file = temp_dir / f"telegram_tts_{timestamp}.wav"
            try:
                descriptor.generate_audio(spoken_text, voice_id or descriptor.default_voice, 1.0, str(audio_file))
                logger.info(f"Generated {provider_id} TTS audio: {audio_file} ({os.path.getsize(audio_file)} bytes), voice={voice_id}")
                return audio_file
            except ImportError:
                logger.warning(f"{provider_id} TTS library not available")
            except ValueError as e:
                logger.warning("%s TTS unavailable for Telegram voice note: %s", provider_id, e)
            except Exception as e:
                logger.error(f"Failed to generate {provider_id} TTS audio: {e}", exc_info=True)

        except Exception as e:
            logger.error(f"Failed to generate TTS audio: {e}", exc_info=True)
        return None

    @staticmethod
    def _convert_wav_to_ogg(wav_path):
        """Convert a WAV file to OGG Opus for Telegram voice notes.

        Returns the Path to the OGG file, or the original WAV path on failure.
        """
        from pathlib import Path
        ogg_path = Path(str(wav_path).rsplit('.', 1)[0] + '.ogg')
        try:
            import subprocess
            result = subprocess.run(
                ['ffmpeg', '-y', '-i', str(wav_path), '-c:a', 'libopus', '-b:a', '64k', str(ogg_path)],
                capture_output=True, text=True, timeout=30,
            )
            if result.returncode == 0 and ogg_path.exists():
                wav_size = wav_path.stat().st_size
                ogg_size = ogg_path.stat().st_size
                logger.info(f"[Telegram] Converted WAV→OGG Opus: {wav_size:,} → {ogg_size:,} bytes ({ogg_size * 100 // wav_size}%)")
                return ogg_path
            logger.warning(f"[Telegram] ffmpeg WAV→OGG failed: {result.stderr[:200]}")
        except FileNotFoundError:
            logger.debug("[Telegram] ffmpeg not found — sending WAV as-is")
        except Exception as e:
            logger.warning(f"[Telegram] WAV→OGG conversion failed: {e}")
        return wav_path

    def _telegram_cleanup_temp_files(self, audio_file, screenshot_file, analyzed_image_path):
        """Clean up temporary files after sending to Telegram."""
        try:
            if audio_file and audio_file.exists():
                audio_file.unlink()
            if screenshot_file and screenshot_file.exists():
                if "decisions_ai_telegram" in str(screenshot_file) or "temp" in str(screenshot_file).lower():
                    screenshot_file.unlink()
            if analyzed_image_path and os.path.exists(analyzed_image_path):
                if "decisions_ai_telegram" in str(analyzed_image_path) or "decisions_ai_telegram_analyzed" in str(analyzed_image_path):
                    os.unlink(analyzed_image_path)
        except Exception as e:
            logger.warning(f"Failed to clean up temp files: {e}")

    # ------------------------------------------------------------------
    # send_file_to_telegram
    # ------------------------------------------------------------------

    def _evt_send_file_to_telegram(self, data):
        file_path = data.get('file_path')
        file_name = data.get('file_name', '')
        file_type = data.get('file_type', 'document')

        logger.info(f"[EVENT QUEUE] Received send_file_to_telegram event: file_path={file_path}, file_type={file_type}")

        has_tm = hasattr(self, 'telegram_manager')
        connected = has_tm and self.telegram_manager.is_connected() if has_tm else False

        explicit_artifact_intent = bool(
            data.get('explicit_artifact_intent')
            or data.get('explicit_user_request')
            or data.get('allow_artifacts')
        )

        if has_tm and file_path:
            try:
                if not os.path.exists(file_path) or os.path.getsize(file_path) <= 0:
                    logger.warning("[EVENT QUEUE] Skipping empty or missing Telegram file: %s", file_path)
                    _ack_send_to_telegram(data, ok=False, message="Telegram file was missing or empty", file_path=file_path)
                    return
            except OSError:
                logger.warning("[EVENT QUEUE] Skipping unreadable Telegram file: %s", file_path)
                _ack_send_to_telegram(data, ok=False, message="Telegram file was unreadable", file_path=file_path)
                return
            if not explicit_artifact_intent:
                logger.info("[EVENT QUEUE] Skipping unsolicited Telegram file: %s", file_path)
                _ack_send_to_telegram(data, ok=False, message="Unsolicited Telegram file send was skipped", file_path=file_path)
                return
            if not connected:
                logger.warning("[EVENT QUEUE] Telegram not connected; queuing outbound file for reconnect")
            type_text = {
                'image': 'image',
                'audio': 'audio file',
                'video': 'video',
                'document': 'document',
            }.get(file_type, 'file')
            caption = f"Sending {type_text}: {file_name}"
            decision = HumanEngagementService(
                telegram_manager=self.telegram_manager,
                allow_telegram=True,
            ).decide(EngagementIntent(
                source="app_event",
                surface="telegram",
                kind="artifact_delivery",
                priority="normal",
                subject_type="file",
                subject_id=str(file_path),
                state_fingerprint=str(os.path.getmtime(file_path)),
                body=caption,
                attachments=[EngagementAttachment(path=file_path, kind=file_type, name=file_name)],
                explicit_artifact_intent=True,
            ))
            if not decision.should_send:
                logger.info("[EVENT QUEUE] Engagement policy suppressed Telegram file: %s", decision.suppress_reason)
                _ack_send_to_telegram(
                    data,
                    ok=False,
                    message=f"Engagement policy suppressed file delivery: {decision.suppress_reason}",
                    file_path=file_path,
                )
                return
            caption = decision.final_text or caption

            ack_id = str(data.get("ack_id") or "").strip()
            token = f"ack:{ack_id}" if ack_id else None
            if file_type == 'image':
                sent = self.telegram_manager.send_to_telegram(text=caption, screenshot_path=file_path, interaction_token=token)
            elif file_type == 'audio':
                sent = self.telegram_manager.send_to_telegram(text=caption, audio_file_path=file_path, interaction_token=token)
            elif file_type == 'video':
                sent = self.telegram_manager.send_to_telegram(text=caption, video_path=file_path, interaction_token=token)
            else:
                sent = self.telegram_manager.send_to_telegram(text=caption, document_path=file_path, interaction_token=token)
            delivered = sent is not False
            _ack_send_to_telegram(
                data,
                ok=delivered,
                message="Telegram file delivery succeeded" if delivered else "Telegram rejected the outbound file",
                message_id=_telegram_delivery_message_id(self.telegram_manager) or None,
                file_path=file_path,
            )
            logger.info(f"[EVENT QUEUE] ✅ Sent {file_type} to Telegram: {file_name}")
        else:
            logger.warning(f"[EVENT QUEUE] ⚠️ Cannot send file - has_manager={has_tm}, connected={connected}, file_path={file_path}")
            _ack_send_to_telegram(data, ok=False, message="Telegram manager or file path missing", file_path=file_path)


"""Chat activation affinity, vision message formatting, and turn lifecycle helpers."""
import asyncio
import logging
import os
import time

from distr.core.agent.services.llm.text_utils import clean_text_for_tts

logger = logging.getLogger(__name__)


def _attached_image_instruction(image_path: str) -> str:
    return (
        f"[Attached image: the image attached to this message is ALREADY saved on disk at {image_path}. "
        f"If the user is asking to edit, re-render, fix, or tweak the attached image, call `image_generator` directly "
        f"with this path and their exact instructions. "
        f"If the user is asking to analyse or describe the attached image, call `vision_analyzer` directly with this path. "
        f"Do NOT search the filesystem or use `execute_code` to find the image. "
        f"Do NOT say you don't have the photo or cannot generate images.]"
    )


def _with_attached_image_instruction(content, image_path: str):
    """Add the saved attachment path and tool instruction to this turn's user content."""
    note = _attached_image_instruction(image_path)
    if isinstance(content, str):
        return f"{content}\n\n{note}" if content else note
    if isinstance(content, list):
        updated = []
        inserted = False
        for part in content:
            if (
                not inserted
                and isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                text = part["text"]
                updated.append({**part, "text": f"{text}\n\n{note}" if text else note})
                inserted = True
            else:
                updated.append(part)
        if not inserted:
            updated.insert(0, {"type": "text", "text": note})
        return updated
    return content


class TurnActivationMixin:

    def _inject_turn_side_context(self, user_text: str, user_content: str) -> str:
        """Pin clipboard contents and remembered user parameters onto this turn."""
        content = str(user_content or "")
        try:
            from distr.core.agent.clipboard_intake import inject_clipboard_into_turn

            content = inject_clipboard_into_turn(user_text, content)
        except Exception:
            logger.debug("Clipboard intake injection failed", exc_info=True)
        try:
            from distr.core.agent.user_parameter_memory import inject_remembered_parameters

            content = inject_remembered_parameters(self, user_text, content)
        except Exception:
            logger.debug("User-parameter injection failed", exc_info=True)
        return content

    def _activate_requested_chat_for_turn(self, requested_chat_id: int | None) -> None:
        """Reassert chat affinity inside the async turn, after scheduling delays."""
        if requested_chat_id is None or not getattr(self, "chat_manager", None):
            return
        try:
            requested = int(requested_chat_id)
            current = self.chat_manager.get_current_chat()
            if current != requested:
                self.chat_manager.set_current_chat(requested)
            if hasattr(self, "on_chat_changed"):
                self.on_chat_changed(requested)
        except Exception:
            logger.warning(
                "Could not activate requested chat %s for input turn",
                requested_chat_id,
                exc_info=True,
            )

    async def process_chat_input(self, text: str, is_telegram: bool = False,
                                  uploaded_image_path: str = None, speaker_enabled=None,
                                  telegram_input_type: str = None,
                                  external_surface: str | None = None,
                                  external_request_id: str | None = None,
                                  skip_user_persist: bool = False,
                                  requested_chat_id: int | None = None):
        """Process text input from chat window. Unified for all providers."""
        self._cancelled = False
        self._last_turn_failed = False
        self._active_chat_stream_id = None
        self._chat_stream_terminal_emitted = False
        self._interruption_cleanup_key = None
        if hasattr(self, '_generation_requested_at'):
            self._generation_requested_at = time.monotonic()
        await asyncio.sleep(0)
        self._activate_requested_chat_for_turn(requested_chat_id)

        if speaker_enabled is not None:
            self._speaker_enabled = bool(speaker_enabled)

        logger.debug("%s: Processing chat input: '%s...' (is_telegram=%s)",
                     self._get_provider_name(), text[:50], is_telegram)

        self._is_telegram_request = is_telegram
        self._uploaded_image_path = uploaded_image_path
        from distr.core.agent.tools.vision.turn_image import bind_image_tools
        bind_image_tools(self)
        self._telegram_input_type = telegram_input_type if telegram_input_type in ("text", "voice") else None
        self._external_surface = str(external_surface or '').strip().lower() or None
        self._external_request_id = str(external_request_id or '').strip() or None

        if not is_telegram:
            self._arm_desktop_tts()
        elif is_telegram:
            import threading
            threading.current_thread().telegram_request = True
            if self._telegram_input_type:
                threading.current_thread().telegram_input_type = self._telegram_input_type
            if self._external_surface:
                threading.current_thread().external_surface = self._external_surface
            if self._external_request_id:
                threading.current_thread().external_request_id = self._external_request_id

        # Verify chat provider matches this service
        provider_name = self._get_provider_name()
        if self.chat_manager:
            current_chat_id = self.chat_manager.get_current_chat()
            if current_chat_id:
                try:
                    from distr.core.db import get_session, Chat
                    session = get_session()
                    chat = session.get(Chat, current_chat_id)
                    if chat and chat.provider:
                        p = (chat.provider or "").strip().lower()
                        if p and p != provider_name.lower():
                            logger.error("%s cannot process chat with provider '%s'. Rejecting.",
                                         self._get_provider_name(), chat.provider)
                            session.close()
                            if is_telegram:
                                self._telegram_fallback_text = (
                                    f"I could not process that request because this chat uses "
                                    f"{chat.provider} while the active agent uses {provider_name}. "
                                    "Please retry."
                                )
                                self._emit_telegram_response("", "")
                                if self.event_queue:
                                    self.event_queue.put(
                                        ('typing_indicator_changed', {'show': False}),
                                        block=False,
                                    )
                                self._cleanup_telegram_flags()
                            return
                    session.close()
                except Exception as e:
                    logger.warning("Could not verify chat provider: %s", e)

        from distr.core.agent.services.llm.bulk_instruction import should_bypass_fast_action_detection
        from distr.core.human_engagement import desktop_conversation_reference, remote_user_reply_text

        telegram_turn = is_telegram and self._external_surface in (None, "telegram")
        original_text = remote_user_reply_text(text) if telegram_turn or text.startswith("[Conversation reference]\n") else text
        self._bypass_fast_actions_for_turn = bool(
            skip_user_persist or original_text != text or should_bypass_fast_action_detection(text)
        )
        self._ensure_user_message_persisted(original_text, skip=skip_user_persist)
        if not skip_user_persist and not getattr(self, "_is_automation_turn", False):
            try:
                from distr.core.agent.memory_capture import capture as _capture_memory

                _capture_memory(original_text, chat_id=requested_chat_id or getattr(self, "current_chat_id", None))
            except Exception:
                logger.debug("Memory capture skipped", exc_info=True)

        # Handle vision input
        from distr.core.agent.services.llm.image_utils import (
            get_image_path_from_context, convert_image_to_base64,
            check_vision_model_support, analyze_image_with_vision_llm,
        )

        from distr.core.agent.services.llm.bulk_instruction import augment_bulk_instruction

        user_message_content = augment_bulk_instruction(
            desktop_conversation_reference(text) if not is_telegram and not external_surface else text,
            source="telegram" if is_telegram else "chat",
        )
        if isinstance(user_message_content, str):
            user_message_content = self._maybe_inject_rag_context(user_message_content)
        if isinstance(user_message_content, str):
            user_message_content = self._ground_state_question(text, user_message_content)
        if isinstance(user_message_content, str):
            user_message_content = self._apply_plan_step(text, user_message_content)
        if isinstance(user_message_content, str):
            user_message_content = self._ground_surface_conversation(text, user_message_content)
        if isinstance(user_message_content, str):
            inject = getattr(self, "_inject_turn_side_context", None)
            if callable(inject):
                user_message_content = inject(original_text, user_message_content)
            else:
                try:
                    from distr.core.agent.clipboard_intake import inject_clipboard_into_turn
                    from distr.core.agent.user_parameter_memory import inject_remembered_parameters

                    user_message_content = inject_clipboard_into_turn(original_text, user_message_content)
                    user_message_content = inject_remembered_parameters(
                        self, original_text, user_message_content
                    )
                except Exception:
                    logger.debug("Turn side-context injection failed", exc_info=True)
        referent = getattr(self, "_anaphora_referent", "")
        if referent and isinstance(user_message_content, str):
            from distr.core.agent.anaphora import referent_hint

            user_message_content = user_message_content.rstrip() + "\n\n" + referent_hint(referent)
            self._anaphora_referent = ""
        image_path = get_image_path_from_context(uploaded_image_path)

        if image_path and os.path.exists(image_path):
            logger.debug("Image found: %s", image_path)
            user_message_content = await self._image_turn_content(
                image_path, text, user_message_content, provider_name, is_telegram
            )
            user_message_content = _with_attached_image_instruction(user_message_content, image_path)
        elif image_path:
            logger.warning("Image path provided but file doesn't exist: %s", image_path)

        # If no image is attached to this turn, let the LLM know when a recent uploaded
        # photo or generated render is already saved on disk for image_generator follow-ups.
        if not image_path and isinstance(user_message_content, str):
            try:
                from distr.core.agent.tools.vision.image_generator import (
                    has_recent_image_context,
                    load_image_context,
                )
                if has_recent_image_context():
                    img_ctx = load_image_context()
                    have_parts = []
                    if img_ctx.get("last_uploaded_image"):
                        have_parts.append(f"original uploaded photo ({img_ctx['last_uploaded_image']})")
                    if img_ctx.get("last_generated_image"):
                        have_parts.append(f"latest generated render ({img_ctx['last_generated_image']})")
                    if have_parts:
                        user_message_content = (
                            f"{user_message_content}\n\n"
                            f"[Active image context: {', '.join(have_parts)} are ALREADY saved on disk and "
                            f"are automatically attached as reference images when you call the `image_generator` tool. "
                            f"If the user is asking to edit, re-render, fix, or tweak an image, call `image_generator` directly "
                            f"with their exact instructions. Do NOT say you don't have the photo or cannot generate images.]"
                        )
            except Exception:
                pass

        from distr.core.telegram_operational_context import refresh_operational_context
        from distr.core.channel_context import refresh_channel_context

        active_chat_id = requested_chat_id or getattr(self, "current_chat_id", None)
        if not active_chat_id and getattr(self, "chat_manager", None):
            try:
                active_chat_id = self.chat_manager.get_current_chat()
            except Exception:
                active_chat_id = None

        self._telegram_operational_briefing = refresh_operational_context(
            self._messages, original_text, is_telegram=telegram_turn,
            chat_id=active_chat_id,
        )
        turn_channel = self._external_surface or ("telegram" if is_telegram else "desktop")
        refresh_channel_context(
            self._messages,
            current_channel=turn_channel,
            chat_id=active_chat_id,
        )
        last = self._messages[-1] if self._messages else {}
        replaying = bool(getattr(self, "_failover_replay", False)) or bool(getattr(self, "_failover_tried", None))
        if not (replaying and last.get("role") == "user" and str(last.get("content")) == str(user_message_content)):
            self._messages.append({"role": "user", "content": user_message_content})

        # Cancel any running background chain before starting new generation
        if hasattr(self, '_background_chain') and self._background_chain:
            self._background_chain.cancel()
            self._background_chain = None

        if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
            self._cancelled = True
            self._generation_task.cancel()
            try:
                await self._generation_task
            except asyncio.CancelledError:
                pass
            self._cancelled = False

        # New response supersedes any generation still unwinding in the
        # background (e.g. a blocking tool). Its token no longer matches, so it
        # will not push a second spoken reply.
        self._response_generation = getattr(self, '_response_generation', 0) + 1

        try:
            from distr.core.provider_failover import is_chat_capable_model

            chat_capable = is_chat_capable_model(getattr(self, "_model_name", ""))
        except Exception:
            chat_capable = True
        if not chat_capable:
            # Batch-only / embedding / speech models can never answer a chat
            # turn; fail over before calling the provider at all.
            await self._surface_model_error(
                RuntimeError(
                    f"{getattr(self, '_model_name', '')} cannot be used with the chat/completions endpoint"
                ),
                operation="generate a response",
            )
            return

        finish_bulk = getattr(self, "_maybe_finish_bulk_job_escalation", None)
        if callable(finish_bulk) and await finish_bulk(
            user_message_content if isinstance(user_message_content, str) else original_text,
            requested_chat_id=requested_chat_id,
        ):
            return

        self._generation_task = asyncio.create_task(self._generate_response())

    async def _maybe_finish_bulk_job_escalation(
        self,
        user_text: str,
        *,
        requested_chat_id: int | None = None,
        tool_rounds: int = 0,
        premature_promise: bool = False,
    ) -> bool:
        """Hand a bulk main-chat job to the durable runner. True means Flash should not continue."""
        try:
            from distr.core.agent.bulk_job_escalation import maybe_escalate_main_chat_bulk_job

            chat_id = requested_chat_id or getattr(self, "current_chat_id", None)
            if not chat_id and getattr(self, "chat_manager", None):
                try:
                    chat_id = self.chat_manager.get_current_chat()
                except Exception:
                    chat_id = None
            escalated = await maybe_escalate_main_chat_bulk_job(
                self,
                user_text,
                chat_id=int(chat_id) if chat_id else None,
                tool_rounds=tool_rounds,
                premature_promise=premature_promise,
            )
            if not escalated:
                return False
            self._messages.append({"role": "assistant", "content": escalated})
            if self.chat_manager and chat_id:
                try:
                    self.chat_manager.add_assistant_message(int(chat_id), escalated)
                except Exception:
                    logger.debug("Could not persist bulk-job receipt", exc_info=True)
            if getattr(self, "event_queue", None):
                self.event_queue.put(("chat_stream_token", {"token": escalated}), block=False)
                self.event_queue.put(("typing_indicator_changed", {"show": False}), block=False)
                if chat_id:
                    self.event_queue.put(
                        ("chat_stream_finished", {"chat_id": int(chat_id), "response_text": escalated}),
                        block=False,
                    )
            return True
        except Exception:
            logger.debug("Bulk-job escalation skipped", exc_info=True)
            return False

    async def _image_turn_content(self, image_path, text, user_message_content, provider_name, is_telegram=False):
        """Native image block when the chat model reads images; otherwise a vision-model description."""
        from distr.core.agent.services.llm.image_utils import (
            check_vision_model_support, convert_image_to_base64,
        )
        from distr.core.agent.services.llm.bulk_instruction import augment_bulk_instruction

        if check_vision_model_support(self._model_name, provider_name):
            try:
                base64_image, mime_type = convert_image_to_base64(image_path)
                logger.debug("Image embedded in message (native vision)")
                return self._format_vision_message(user_message_content, base64_image, mime_type)
            except Exception as e:
                logger.error("Failed to embed image: %s", e, exc_info=True)
                return augment_bulk_instruction(text, source="telegram" if is_telegram else "chat")
        return await self._describe_image_for_text_model(image_path, text, user_message_content)

    async def _describe_image_for_text_model(self, image_path, text, user_message_content):
        """Selected model cannot read images: describe it with the configured vision model."""
        from distr.core.agent.services.llm.image_utils import (
            analyze_image_with_vision_llm, resolve_vision_model,
        )

        base = user_message_content if isinstance(user_message_content, str) else text
        vision = resolve_vision_model()
        if not vision:
            return (
                "[The user attached an image, but the selected model cannot read images and no "
                "vision model is configured (Settings > LLMs > Vision model). Tell the user this "
                "plainly and do not guess what the image shows.]\n\n" + base
            )
        analysis = await analyze_image_with_vision_llm(image_path, text)
        if not analysis or analysis.startswith("[Image analysis failed"):
            return (
                f"[The user attached an image, but the vision model {vision[1]} could not describe it. "
                "Tell the user this plainly and do not guess what the image shows.]\n\n" + base
            )
        return f"Image description from {vision[1]}: {analysis}\n\n{base}"

    def _store_uploaded_image_on_row(self, chat_row_id):
        """Record this turn's uploaded image on the user chat row so transcripts show it."""
        image_path = getattr(self, "_uploaded_image_path", None)
        if not chat_row_id or not image_path:
            return
        try:
            from distr.core.db import get_session, Chat

            session = get_session()
            try:
                row = session.get(Chat, int(chat_row_id))
                if row is not None and not row.image:
                    row.image = str(image_path)
                    session.commit()
            finally:
                session.close()
        except Exception as e:
            logger.warning("Could not store uploaded image on chat row %s: %s", chat_row_id, e)

    def _format_vision_message(self, text: str, base64_image: str, mime_type: str):
        """Format a vision message. Override in subclass for provider-specific format."""
        return [
            {"type": "text", "text": text},
            {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{base64_image}"}}
        ]

    # ------------------------------------------------------------------ #
    #  process_frame                                                      #
    # ------------------------------------------------------------------ #

    async def process_frame(self, frame, direction):
        """Process incoming frames — common routing for all providers."""
        from distr.core.agent.libs import (
            StartFrame, CancelFrame, ErrorFrame, InterruptionFrame, TranscriptionFrame,
            UserStartedSpeakingFrame, TextFrame,
            LLMFullResponseStartFrame, LLMFullResponseEndFrame,
        )
        from distr.core.agent.services.llm.fast_action_detector import detect_fast_action, ActionType
        from distr.core.agent.tools.base import fast_tool_matcher

        self._pipeline_direction = direction
        capture = getattr(frame, "metadata", {}).get("ptt_capture")
        if capture is not None and not capture["valid"]:
            return

        if isinstance(frame, StartFrame):
            await super().process_frame(frame, direction)
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, CancelFrame):
            if hasattr(self, '_generation_requested_at') and self._generation_requested_at > 0:
                now = time.monotonic()
                if (now - self._generation_requested_at) < 0.5:
                    logger.debug("LLM: Ignoring stale CancelFrame (%.0fms since generation requested)",
                                 (now - self._generation_requested_at) * 1000)
                    return
            self._cancelled = True
            if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
                self._generation_task.cancel()
            if hasattr(self, '_background_chain') and self._background_chain:
                self._background_chain.cancel()
                self._background_chain = None
            self._emit_interruption_cleanup()
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, UserStartedSpeakingFrame):
            if self._is_hands_free:
                if self._is_dictation_transcript() or self._has_active_tool_or_background_work():
                    logger.info(
                        "LLM: Preserving active tool/background turn on hands-free VAD onset (dictating=%s)",
                        self._is_dictation_transcript(),
                    )
                    await self.push_frame(frame, direction)
                    return
                self._cancelled = True
                if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
                    self._generation_task.cancel()
                if hasattr(self, '_background_chain') and self._background_chain:
                    self._background_chain.cancel()
                    self._background_chain = None
                self._emit_interruption_cleanup()
                await self.push_frame(frame, direction)
            return

        if isinstance(frame, InterruptionFrame):
            # Distinguish an explicit Stop / Cancel / Agent PTT interruption
            # (where command_handler set self._cancelled = True beforehand) from
            # an unsolicited VAD or dictation InterruptionFrame.
            explicit_cancel = bool(getattr(self, "_cancelled", False))
            if not explicit_cancel:
                if self._is_dictation_transcript():
                    logger.info("LLM: Forwarding dictation InterruptionFrame to TTS without cancelling active agent work")
                    await self.push_frame(frame, direction)
                    return
                if not getattr(self, "_is_hands_free", False) and not getattr(self, "_ptt_active", False):
                    logger.debug("LLM: Ignoring unsolicited VAD InterruptionFrame in PTT mode")
                    await self.push_frame(frame, direction)
                    return
                if getattr(self, "_is_hands_free", False) and self._has_active_tool_or_background_work():
                    logger.info(
                        "LLM: Preserving active tool/background turn during hands-free InterruptionFrame until confirmed speech"
                    )
                    await self.push_frame(frame, direction)
                    return
            self._cancelled = True
            if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
                self._generation_task.cancel()
            if hasattr(self, '_background_chain') and self._background_chain:
                self._background_chain.cancel()
                self._background_chain = None
            self._emit_interruption_cleanup()
            await self.push_frame(frame, direction)
            return

        # STT can finish a released dictation with an empty result or an error.
        # Close that dictation so it cannot claim the next agent transcript.
        if getattr(self, '_dictation_release_pending', False) and (
            isinstance(frame, ErrorFrame)
            or (isinstance(frame, TranscriptionFrame) and not frame.text.strip())
        ):
            self._stop_dictation()
            if isinstance(frame, ErrorFrame):
                await self.push_frame(frame, direction)
            return

        if isinstance(frame, ErrorFrame) and getattr(self, '_voice_capture_pending', False):
            self._voice_capture_pending = False
            cid = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
            if cid:
                self._notify_transcription_progress(
                    int(cid),
                    "I couldn't transcribe that. Please try again.",
                    done=True,
                )
            logger.warning("LLM: PTT transcription failed; cleared pending voice capture")
            await self.push_frame(frame, direction)
            return

        if isinstance(frame, TranscriptionFrame):
            self._cancelled = False
            text = frame.text.strip()
            if not text:
                capture_was_pending = bool(getattr(self, '_voice_capture_pending', False))
                if hasattr(self, '_voice_capture_pending'):
                    self._voice_capture_pending = False
                if capture_was_pending:
                    cid = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
                    if cid:
                        self._notify_transcription_progress(
                            int(cid),
                            "I couldn't hear that. Please try again.",
                            done=True,
                        )
                    logger.warning("LLM: PTT capture completed without speech")
                else:
                    logger.info("LLM: Received empty TranscriptionFrame — ignoring")
                return

            text_lower = text.lower().strip()

            # Dictation is a text-entry mode. It must win before wake phrases,
            # voice commands, fast actions, duplicate tracking, or the
            # conversational agent can see the transcript.
            if self._is_dictation_transcript():
                logger.info("Dictation: Received transcription for text entry: '%s'", text[:100])
                cid = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
                if cid:
                    self._notify_transcription_progress(
                        int(cid), "", False, False, discard_live_preview=True
                    )
                if (
                    getattr(self, "_dictation_output_mode", "") != "context"
                    and not getattr(self, '_dictation_one_shot', False)
                    and self._check_dictation_commands(text_lower, text)
                ):
                    return
                self._last_dictation_transcription_mono = time.monotonic()
                text_to_type = self._process_dictation_text(text)
                if text_to_type:
                    if getattr(self, "_dictation_output_mode", "") == "context":
                        self._feed_dictation_context(text_to_type)
                    await self._type_dictation_text(text_to_type)
                self._one_shot_dictation_armed = False
                release_pending = getattr(self, '_dictation_release_pending', False)
                self._dictation_release_pending = False
                if getattr(self, '_dictation_one_shot', False) or release_pending:
                    self._stop_dictation()
                return

            # Defense in depth: a raw STT frame must belong to an active
            # hands-free/PTT capture. PTT results normally arrive just after
            # key release, so command_handler reserves exactly one pending
            # transcript for that completed capture.
            if hasattr(self, '_voice_capture_pending'):
                voice_authorized = bool(
                    self._is_hands_free
                    or getattr(self, '_ptt_active', False)
                    or self._voice_capture_pending
                )
                if not voice_authorized:
                    logger.warning(
                        "LLM: Rejected transcript without active voice capture: '%s'",
                        text[:100],
                    )
                    return
                if self._voice_capture_pending:
                    self._voice_capture_pending = False

            logger.info("LLM: Received transcription: '%s'", text[:100])
            # Drop duplicate frames (e.g. PTT / pipeline emits the same utterance twice in a row)
            _now = time.monotonic()
            if (
                text == getattr(self, '_last_ptt_transcription_text', None)
                and (_now - getattr(self, '_last_ptt_transcription_mono', 0.0)) < 2.5
            ):
                logger.warning(
                    "LLM: Duplicate TranscriptionFrame within 2.5s — ignoring (%.50s…)",
                    text,
                )
                if self._is_dictation_transcript() and getattr(self, '_dictation_one_shot', False):
                    cid = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
                    if cid:
                        self._notify_transcription_progress(
                            int(cid), "", False, False, discard_live_preview=True
                        )
                    self._stop_dictation()
                return
            self._last_ptt_transcription_text = text
            from distr.core.agent.language_detect import update_turn_language_from_text

            language = getattr(frame, "language", None)
            update_turn_language_from_text(text, stt_hint=getattr(language, "value", language))
            self._last_ptt_transcription_mono = _now

            # Agent PTT / hands-free utterance — never keep stale interrupt flags.
            self._one_shot_dictation_armed = False
            self._prepare_agent_voice_response()
            if not self._is_listening:
                if self._check_start_listening_command(text_lower):
                    return
                return

            # Live preview for web chat only when the transcript is going to the agent.
            cid = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
            if cid:
                self._notify_transcription_progress(int(cid), text, False, False)

            if self._check_dictation_commands(text_lower, text):
                return

            # Voice commands
            if await self._check_and_execute_voice_command(text_lower, direction):
                return

            # The agent decides whether this is work or conversation. We used to
            # route work-intent text to WorkIntake here, before the model ran,
            # using English phrase heuristics — brittle, and it swallowed remarks
            # that merely mentioned work words. The model now routes work itself
            # with the ticket/development tools when it judges that is what was
            # asked; see the WORK ROUTING guidance in the system prompt.

            # Fast action detection
            from distr.core.agent.services.llm.bulk_instruction import should_bypass_fast_action_detection
            has_clipboard_context = any(
                'CLIPBOARD CONTENT:' in msg.get('content', '')
                for msg in self._messages[-5:] if msg.get('role') == 'tool'
            )
            fast_action = None
            if not should_bypass_fast_action_detection(text):
                fast_action = detect_fast_action(text, has_clipboard_context)

            can_execute_directly = (
                fast_action is not None
                and fast_action.confidence >= 0.9
                and fast_action.action_type != ActionType.CONVERSATIONAL
                and (fast_action.action_type != ActionType.UNKNOWN or fast_action.tool_name)
            )
            if can_execute_directly and self._defer_anaphoric_fast_action(fast_action, text):
                can_execute_directly = False
            if can_execute_directly:
                if self._should_defer_type_text_fast_action(fast_action, text):
                    if getattr(self, "_type_text_fa_soft_defer", False):
                        logger.info("⚡ TYPE_TEXT FA soft-deferred; continuing without FA")
                        can_execute_directly = False
                    else:
                        logger.info("⚡ TYPE_TEXT FA suppressed (debounce/duplicate)")
                        return
            if can_execute_directly:
                logger.info("⚡ FAST ACTION: %s (confidence %.2f)", fast_action.action_type.value, fast_action.confidence)
                self._processed_fast_actions.clear()
                current_chat_id = self._ensure_user_message_persisted(text)
                self._messages.append({"role": "user", "content": text})
                if await self._execute_fast_action(fast_action, current_chat_id):
                    return

            # Fast tool matcher fallback
            fast_match = fast_tool_matcher(text, self._tools, self._tools_dict)
            if fast_match:
                tool, args, confidence = fast_match
                logger.debug("Fast tool match: %s (confidence=%.1f%%)", tool.name, confidence * 100)
                current_chat_id = self._ensure_user_message_persisted(text)
                self._messages.append({"role": "user", "content": text})

                # Signal the UI that the agent is working
                if self.event_queue and current_chat_id:
                    self._mark_chat_stream_started(current_chat_id)
                    self.event_queue.put(('typing_indicator_changed', {'show': True}), block=False)
                    self.event_queue.put(('chat_stream_started', {'chat_id': current_chat_id}), block=False)

                await self.push_frame(LLMFullResponseStartFrame(), direction)

                display_result = None
                try:
                    if 'text' not in args:
                        args['text'] = text
                    args, arg_error = self._normalize_tool_kwargs_for_execution(tool, args)
                    from distr.core.agent.services.llm.tool_execution_policy import (
                        remember_successful_tool_call,
                        sanitized_tool_arguments,
                        tool_execution_block_reason,
                    )
                    from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                    if arg_error:
                        result = arg_error
                        tool_status = "failed"
                    else:
                        block_reason = tool_execution_block_reason(
                            self, tool.name, args, text
                        )
                    record_tool_start(
                        current_chat_id,
                        tool.name,
                        instruction_hint=text[:160],
                        metadata={"arguments": sanitized_tool_arguments(args)},
                    )
                    if arg_error:
                        pass
                    elif block_reason:
                        result = block_reason
                        tool_status = "failed"
                    else:
                        loop = asyncio.get_running_loop()
                        result = await loop.run_in_executor(
                            None, lambda t=tool, a=args: t._run(**a)
                        )
                        tool_status = "completed"
                        remember_successful_tool_call(
                            self, tool.name, args, text, result
                        )

                    if hasattr(tool, '_read_task') and tool._read_task:
                        try:
                            await tool._read_task
                        except Exception as e:
                            logger.error("Error awaiting read task: %s", e)
                        finally:
                            tool._read_task = None

                    record_tool_execution(
                        current_chat_id,
                        tool.name,
                        str(result),
                        tool_status,
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(args)},
                    )

                    # Convert raw tool result to a natural response for chat/TTS
                    display_result = "Done"
                    if result and isinstance(result, str):
                        r = result.strip()
                        if r.startswith("Error") or "error" in r.lower() or "failed" in r.lower():
                            display_result = r[:200]
                        elif r.startswith("{") and '"silent"' in r:
                            display_result = ""  # Silent tool (legacy JSON)
                        elif (
                            getattr(tool, "name", "") in _FAST_MATCH_TOOLS_SHOW_FULL_RESULT
                            and not r.startswith("{")
                        ):
                            display_result = r
                        # Otherwise just "Done" (mouse/clipboard-style tools)

                    if self.chat_manager and current_chat_id and display_result:
                        self.chat_manager.add_assistant_message(current_chat_id, display_result)
                    self._messages.append({"role": "assistant", "content": display_result or "Done"})

                    if (
                        self._tts_service
                        and self._speaker_enabled
                        and display_result
                        and not getattr(self, '_is_telegram_request', False)
                    ):
                        cleaned = clean_text_for_tts(display_result)
                        if cleaned:
                            timing = getattr(self, "_audio_timing", None)
                            if timing is not None and "llm_first_token" not in timing.stages:
                                timing.mark("llm_first_token")
                            await self.push_frame(TextFrame(text=cleaned))
                except Exception as e:
                    logger.error("Error running fast tool %s: %s", tool.name, e, exc_info=True)
                finally:
                    if (
                        getattr(self, '_is_telegram_request', False)
                        and self.event_queue
                        and display_result
                    ):
                        self._telegram_fallback_text = display_result
                        self._emit_telegram_response("", "")
                    await self.push_frame(LLMFullResponseEndFrame(), direction)
                    # Signal the UI that the agent is done
                    if self.event_queue and current_chat_id:
                        self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
                        self._emit_chat_stream_finished(display_result or "")
                    if getattr(self, '_is_telegram_request', False):
                        self._cleanup_telegram_flags()
                return

            # Normal LLM generation
            voice_chat_id = self._ensure_user_message_persisted(text)
            try:
                from distr.core.channel_context import refresh_channel_context

                refresh_channel_context(
                    self._messages,
                    current_channel="desktop",
                    chat_id=voice_chat_id or getattr(self, "current_chat_id", None),
                )
            except Exception:
                pass
            # Inject clipboard content if the user is asking about it
            from distr.core.human_engagement import desktop_conversation_reference

            user_content = desktop_conversation_reference(text)
            if isinstance(user_content, str):
                inject = getattr(self, "_inject_turn_side_context", None)
                if callable(inject):
                    user_content = inject(text, user_content)
                else:
                    try:
                        from distr.core.agent.clipboard_intake import inject_clipboard_into_turn
                        from distr.core.agent.user_parameter_memory import inject_remembered_parameters

                        user_content = inject_clipboard_into_turn(text, user_content)
                        user_content = inject_remembered_parameters(self, text, user_content)
                    except Exception:
                        logger.debug("Voice turn side-context injection failed", exc_info=True)
            if isinstance(user_content, str):
                try:
                    from distr.core.agent.tools.vision.image_generator import (
                        has_recent_image_context,
                        load_image_context,
                    )
                    if has_recent_image_context(max_age_seconds=7200.0):
                        img_ctx = load_image_context()
                        have_parts = []
                        if img_ctx.get("last_uploaded_image"):
                            have_parts.append(f"original uploaded photo ({img_ctx['last_uploaded_image']})")
                        if img_ctx.get("last_generated_image"):
                            have_parts.append(f"latest generated render ({img_ctx['last_generated_image']})")
                        if have_parts:
                            user_content = (
                                f"{user_content}\n\n"
                                f"[Active image context: {', '.join(have_parts)} are ALREADY saved on disk and "
                                f"are automatically attached as reference images when you call the `image_generator` tool. "
                                f"If the user is asking to edit, re-render, fix, or tweak an image, call `image_generator` directly "
                                f"with their exact instructions. Do NOT say you don't have the photo or cannot generate images.]"
                            )
                except Exception:
                    pass
            self._messages.append({"role": "user", "content": user_content})

            if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
                self._cancelled = True
                self._generation_task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(self._generation_task), timeout=3.0)
                except (asyncio.CancelledError, asyncio.TimeoutError):
                    pass
                self._cancelled = False

            # Supersede any generation still unwinding (a blocking tool can
            # outlive the 3s shield): its token stops it from speaking again.
            self._response_generation = getattr(self, '_response_generation', 0) + 1

            if hasattr(self, '_generation_requested_at'):
                self._generation_requested_at = time.monotonic()
            self._active_chat_stream_id = None
            self._chat_stream_terminal_emitted = False
            self._interruption_cleanup_key = None
            self._generation_task = asyncio.create_task(self._generate_response())
            return

        # All other frames — pass through
        await self.push_frame(frame, direction)

    # ------------------------------------------------------------------ #
    #  send_welcome_message                                               #
    # ------------------------------------------------------------------ #

    async def send_welcome_message(self, agent_name: str = "Heart"):
        """Send a welcome message through the pipeline."""
        from distr.core.agent.libs import LLMFullResponseStartFrame, LLMFullResponseEndFrame, TextFrame

        if self._cancelled:
            return

        if not getattr(self, '_FrameProcessor__started', False):
            setattr(self, '_FrameProcessor__started', True)

        welcome_sentences = await self._build_welcome_sentences(agent_name)

        if self._cancelled:
            return

        full_message = " ".join(welcome_sentences)
        logger.info("AGENT_WELCOME_TEXT: %s", full_message)

        await self.push_frame(LLMFullResponseStartFrame(), getattr(self, '_pipeline_direction', None))

        try:
            if self._speaker_enabled and not self._cancelled:
                await self.push_frame(TextFrame(text=full_message), getattr(self, '_pipeline_direction', None))
                wait_time = max(1.0, len(welcome_sentences) * 0.5)
                await asyncio.sleep(wait_time)
        except asyncio.CancelledError:
            logger.warning("Welcome message task cancelled")
        finally:
            try:
                await self.push_frame(LLMFullResponseEndFrame(), getattr(self, '_pipeline_direction', None))
            except Exception as e:
                logger.error("Failed to push LLMFullResponseEndFrame in welcome: %s", e)

        from distr.core.agent.services.tts.prosody import strip_prosody_tags

        self._messages.append({"role": "assistant", "content": strip_prosody_tags(full_message)})
        self._apply_context_window()

    _LAST_WELCOME_FALLBACK_INDEX: int = -1
    _WELCOME_GREETING_TIMEOUT_SEC: float = 6.0

    @classmethod
    def _fallback_welcome_sentences(cls, user_name: str) -> list[str]:
        """Return an upbeat, prosody-tagged fallback greeting without back-to-back repeats."""
        import random

        has_name = bool(user_name and user_name.lower() not in ("user", "root"))
        if has_name:
            variants = [
                [
                    f"<excited>Hey {user_name}!</excited> <chuckle>",
                    "<warm>So good to see you back. What are we breaking first today?</warm>",
                ],
                [
                    f"<excited>Oh, hey {user_name}!</excited> <laugh>",
                    "<warm>Good to have you here. Ready to cause some productive trouble?</warm>",
                ],
                [
                    f"<excited>Hey {user_name}, there you are!</excited> <chuckle>",
                    "<warm>Glad you're back. What's the chaos on the menu today?</warm>",
                ],
                [
                    f"<excited>Hey {user_name}!</excited> <chuckle>",
                    "<warm>Good to see you. Tell me what we're conquering before the day gets any ideas.</warm>",
                ],
                [
                    f"<excited>Look who survived to log back in, {user_name}!</excited> <laugh>",
                    "<warm>Missed you. What are we tackling first?</warm>",
                ],
                [
                    f"<excited>Hey {user_name}!</excited> <laugh>",
                    "<warm>Good to have you back in the chair. What kind of trouble are we starting?</warm>",
                ],
            ]
        else:
            variants = [
                [
                    "<excited>Hey there!</excited> <chuckle>",
                    "<warm>So good to see you. What are we breaking first today?</warm>",
                ],
                [
                    "<excited>Oh, hey!</excited> <laugh>",
                    "<warm>Good to have you here. Ready to cause some productive trouble?</warm>",
                ],
                [
                    "<excited>Hey, there you are!</excited> <chuckle>",
                    "<warm>Glad you're back. What's the chaos on the menu today?</warm>",
                ],
                [
                    "<excited>Look who's back!</excited> <laugh>",
                    "<warm>Good to see you. What are we tackling first?</warm>",
                ],
            ]

        indices = list(range(len(variants)))
        if len(indices) > 1 and cls._LAST_WELCOME_FALLBACK_INDEX in indices:
            indices.remove(cls._LAST_WELCOME_FALLBACK_INDEX)
        chosen = random.choice(indices)
        cls._LAST_WELCOME_FALLBACK_INDEX = chosen
        return list(variants[chosen])

    def _build_welcome_greeting_prompt(self, agent_name: str, user_name: str) -> str:
        """Build a compact prompt for a fresh, unique spoken startup greeting."""
        from datetime import datetime

        hour = datetime.now().hour
        if 5 <= hour < 12:
            daypart = "morning"
        elif 12 <= hour < 17:
            daypart = "afternoon"
        elif 17 <= hour < 22:
            daypart = "evening"
        else:
            daypart = "late night"

        has_name = bool(user_name and user_name.lower() not in ("user", "root"))
        target = user_name if has_name else "the user"
        persona_raw = str(getattr(self, "_persona", "") or "").strip()
        persona_snippet = f"Your character notes: {persona_raw[:450]}\n" if persona_raw else ""

        return (
            f"You are {agent_name}. {persona_snippet}"
            f"Write ONE fresh, spontaneous spoken startup greeting for {target} (it is currently {daypart}).\n"
            "Rules:\n"
            "- Sound genuinely warm, upbeat, and excited to see them, like a sharp friend who is glad they walked in.\n"
            "- Add a quick, clever spark of dry or slightly dark real-world humor (human and funny, never crude or mean).\n"
            "- Include natural inline voice prosody tags using ONLY: <excited>...</excited>, <warm>...</warm>, "
            "<whisper>...</whisper>, <laugh>, <chuckle>, <sigh>, <pause=150ms>. Include at least <excited> and either <laugh> or <chuckle>.\n"
            "- Keep it to 1 or 2 short spoken sentences (under 25 words total).\n"
            "- Plain spoken words only: no markdown, no emojis, no surrounding quotation marks, no meta commentary.\n"
            "Greeting:"
        )

    @staticmethod
    def _sanitize_generated_welcome_greeting(raw: str) -> str:
        """Validate and clean an LLM-generated startup greeting, preserving prosody tags."""
        if not raw or not isinstance(raw, str):
            return ""
        text = raw.strip().strip('"').strip("'").strip()
        if not text:
            return ""
        # Keep only the first non-empty line if the model appended extra chatter
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            return ""
        candidate = " ".join(lines[:2]).strip()
        cleaned = clean_text_for_tts(candidate, spoken_prose=True, preserve_prosody_tags=True).strip()
        if not cleaned:
            return ""
        from distr.core.agent.services.tts.prosody import strip_prosody_tags

        plain = strip_prosody_tags(cleaned)
        if len(plain) < 4 or len(plain) > 260:
            return ""
        lowered = plain.lower()
        bad_markers = (
            "insufficient credits",
            "quota",
            "api key",
            "as an ai",
            "i cannot",
            "i can't",
            "error:",
        )
        if any(m in lowered for m in bad_markers):
            return ""
        return cleaned

    async def _generate_welcome_greeting(self, prompt: str) -> str:
        """Generate a unique startup greeting. Default uses Ollama; cloud providers override."""
        model_name = getattr(self, "_model_name", None)
        if not model_name:
            return ""
        try:
            import ollama as _ollama

            client = _ollama.AsyncClient(timeout=self._WELCOME_GREETING_TIMEOUT_SEC)
            response = await client.chat(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                options={"keep_alive": -1, "num_predict": 100, "temperature": 0.95},
            )
            return str(response.get("message", {}).get("content", "") or "").strip()
        except Exception as e:
            logger.warning("Dynamic welcome greeting failed via Ollama (%s); using fallback", e)
            return ""

    async def _build_welcome_sentences(self, agent_name: str) -> list:
        """Build a fresh, upbeat spoken startup greeting with automatic fallback.

        Attempts to generate a unique, character-true greeting with prosody tags
        using the active LLM provider. If credits are exhausted, the provider is
        unreachable, times out, or returns unusable text, falls back smoothly to
        a non-repeating upbeat local pool.
        """
        include_interaction = not (hasattr(self, 'event_queue') and self.event_queue is not None)

        def _add_interaction(sentences):
            if include_interaction:
                if self._is_hands_free:
                    sentences.append(f"To get my attention, just use my name {agent_name}, or say 'Agent' or any wake word you prefer.")
                else:
                    sentences.append("To talk to me, just hold down on the oracle and then speak.")
            return sentences

        try:
            from distr.core.agent.owner_identity import owner_name, system_owner_name

            user_name = owner_name(system_owner_name())
        except Exception:
            user_name = ""

        prompt = self._build_welcome_greeting_prompt(agent_name, user_name)
        try:
            raw_greeting = await asyncio.wait_for(
                self._generate_welcome_greeting(prompt),
                timeout=self._WELCOME_GREETING_TIMEOUT_SEC,
            )
            cleaned = self._sanitize_generated_welcome_greeting(raw_greeting)
            if cleaned:
                return _add_interaction([cleaned])
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Dynamic welcome greeting unavailable (%s); using fallback", e)

        return _add_interaction(self._fallback_welcome_sentences(user_name))

    async def _generate_welcome_summary(self, conversation_text: str, agent_name: str) -> str:
        """Generate a welcome summary. Default uses Ollama. Override for other providers."""
        summary_prompt = (
            "Summarize the latest context as a neutral continuity note for the assistant.\n\n"
            f"IMPORTANT:\n"
            f"- Do not include role tags or labels.\n"
            f"- Do not output text like \"User said\" or \"Assistant said\".\n"
            f"- Keep it short and objective, in first-person where needed.\n\n"
            f"Conversation history:\n{conversation_text}\n\n"
            f"Provide a brief, natural summary (max 2 sentences). Just the summary, no explanations:"
        )
        try:
            import ollama as _ollama
            client = _ollama.AsyncClient(timeout=120.0)
            response = await client.chat(
                model=self._model_name,
                messages=[{"role": "user", "content": summary_prompt}],
                options={"keep_alive": -1, "num_predict": 200},
            )
            return response.get('message', {}).get('content', '').strip()
        except Exception as e:
            logger.error("Error generating welcome summary: %s", e, exc_info=True)
            return ""

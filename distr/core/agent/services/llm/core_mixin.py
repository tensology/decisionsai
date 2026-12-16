"""
Shared LLM Service Mixin

Core mixin providing shared utility methods for all LLM services:
- Tool routing (semantic router integration)
- System prompt building and caching
- Chat lifecycle (on_chat_changed, on_chat_deleted, on_chat_cleared)
- process_frame (unified TranscriptionFrame handling)
- process_chat_input (unified text input from web/voice/telegram)
- send_welcome_message (with conversation summaries)
- Setters (listening, hands-free, speaker, agent name, TTS service)

Domain-specific behaviour is composed from separate mixins:
- VoiceDictationMixin  (voice_mixin.py)  — voice commands, dictation
- FastActionMixin      (fast_action_mixin.py) — fast action execution, read-this, clipboard
- TelegramMixin        (telegram_mixin.py) — telegram flag propagation, response emission
"""

import asyncio
import json
import logging
import os
import platform
import re
import time
from typing import Optional

from distr.core.signals import signal_manager
from distr.core.agent.services.llm.text_utils import clean_text_for_tts
from distr.core.agent.services.llm.reflection import SelfReflectionMixin
from .mixins.voice import VoiceDictationMixin
from .mixins.fast_actions import FastActionMixin
from .mixins.telegram import TelegramMixin
from .mixins.tool_wiring import ToolWiringMixin
from .mixins.context_prompt import ContextPromptMixin
from .mixins.turn_activation import TurnActivationMixin

logger = logging.getLogger(__name__)

# Fast-tool matcher runs tools immediately (before the LLM). These tools return
# user-facing prose — show the real result instead of the generic "Done" stub.
_FAST_MATCH_TOOLS_SHOW_FULL_RESULT = frozenset({
    "board_notes",
    "developer_context",
    "get_project_status",
    "list_projects",
    "open_page",
    "query_current_project",
    "switch_project",
    "system_info",
})


class LLMSharedMixin(
    SelfReflectionMixin,
    VoiceDictationMixin,
    FastActionMixin,
    TelegramMixin,
    ToolWiringMixin,
    ContextPromptMixin,
    TurnActivationMixin,
):
    MAX_DROPPED_ITEMS_IN_PROMPT = 30
    _MAX_CONTEXT_TURNS: int = 40
    """
    Mixin providing shared utility methods for LLM services.

    Expects the following attributes on self:
    - event_queue
    - chat_manager
    - _model_name
    - _is_dictating, _is_hands_free, _is_listening
    - _hands_free_before_dictation
    - set_hands_free(enabled)
    """

    def _get_provider_name(self) -> str:
        """Return the provider name for chat persistence. Inferred from class name."""
        return self.__class__.__name__.replace("LLMService", "")

    def _last_user_text_for_failover(self) -> str:
        from distr.core.agent.services.llm.oracle_context import strip_rag_block

        for message in reversed(getattr(self, "_messages", []) or []):
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, list):
                content = " ".join(
                    str(part.get("text") or "") for part in content if isinstance(part, dict)
                )
            return strip_rag_block(str(content or "")).strip()
        return ""

    def _try_provider_failover(self, exc):
        """Hand a provider-down turn to the next keyed provider.

        Returns ``(handled, notice)``. ``handled`` means the session swapped to
        a fallback provider and is replaying the user's message there, so the
        raw provider error must not be shown. ``notice`` is the single plain
        provider-down sentence (also used when no fallback exists).
        """
        try:
            from distr.core.provider_failover import (
                classify_provider_error,
                log_failover,
                next_failover,
                provider_down_notice,
                FAILOVER_CATEGORIES,
            )
        except Exception:
            return False, ""
        tried = list(getattr(self, "_failover_tried", []) or [])
        category = classify_provider_error(exc)
        if category not in FAILOVER_CATEGORIES:
            status = getattr(exc, "status_code", None)
            lowered = str(exc or "").lower()
            is_backup_auth = bool(
                tried
                and (
                    status == 401
                    or any(
                        marker in lowered
                        for marker in (
                            "401",
                            "invalid_token",
                            "authentication_required",
                            "invalid api key",
                            "invalid_api_key",
                        )
                    )
                )
            )
            if not is_backup_auth:
                return False, ""
        provider = self._get_provider_name()
        model = str(getattr(self, "_model_name", "") or "")
        target = next_failover(provider, model, tried=tried, error=exc)
        log_failover("chat", provider, model, exc, target)
        notice = provider_down_notice(provider, model, exc, target)
        handler = getattr(self, "_provider_failover_handler", None)
        user_text = self._last_user_text_for_failover()
        if target is None or not callable(handler) or not user_text:
            if target is not None:
                notice = provider_down_notice(provider, model, exc, None)
            return False, notice
        chat_id = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
        try:
            handled = bool(handler(
                target=target,
                text=user_text,
                chat_id=chat_id,
                notice=notice,
                tried=[*tried, (provider, model)],
                is_telegram=bool(getattr(self, "_is_telegram_request", False)),
            ))
        except Exception:
            logger.warning("Provider failover handler failed", exc_info=True)
            handled = False
        if not handled:
            return False, provider_down_notice(provider, model, exc, None)
        return True, notice

    def _post_provider_notice(self, notice: str) -> None:
        """Show the provider-down notice once (per provider, per 30 minutes)."""
        try:
            from distr.core.provider_failover import classify_provider_error, should_emit_notice

            if not should_emit_notice(self._get_provider_name(), classify_provider_error(notice) or "notice"):
                return
        except Exception:
            pass
        try:
            if self.chat_manager:
                current_chat = self.chat_manager.get_current_chat()
                if current_chat:
                    # Not final: the replay on the backup provider is still coming.
                    # A final save here closed the turn with only the notice, so API
                    # and remote callers got "switched provider" instead of an answer.
                    self.chat_manager.add_assistant_message(current_chat, notice, is_final=False)
                    try:
                        from distr.core.agent.tool_audit import record_tool_execution

                        record_tool_execution(
                            int(current_chat), "provider_failover", notice, "completed",
                            instruction_hint="Switched model provider", chat_visible=True,
                        )
                    except Exception:
                        logger.debug("Could not record provider failover activity", exc_info=True)
        except Exception:
            logger.debug("Could not persist provider notice", exc_info=True)
        if getattr(self, "event_queue", None):
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            try:
                self.event_queue.put(("provider_down_notice", {"notice": notice, "chat_id": chat_id}), block=False)
            except Exception:
                pass

    async def _surface_model_error(self, exc, operation: str = "generate a response") -> str:
        """Show model/provider failures in chat; speak a short human line only."""
        from distr.core.agent.libs import ErrorFrame, TextFrame
        from distr.core.llm_errors import format_model_error, format_model_error_for_tts
        from distr.core.agent.services.llm.text_utils import clean_text_for_tts

        handled, notice = self._try_provider_failover(exc)
        if handled:
            self._post_provider_notice(notice)
            return ""

        self._last_turn_failed = True
        msg = notice or format_model_error(
            exc,
            provider=self._get_provider_name(),
            model=getattr(self, "_model_name", ""),
            operation=operation,
        )
        spoken = ""
        if getattr(self, "_speaker_enabled", False) and not getattr(self, "_is_telegram_request", False):
            spoken = clean_text_for_tts(
                format_model_error_for_tts(
                    exc,
                    provider=self._get_provider_name(),
                    model=getattr(self, "_model_name", ""),
                    operation=operation,
                ),
                spoken_prose=True,
            )
        try:
            if spoken:
                await self.push_frame(TextFrame(text=spoken), getattr(self, "_pipeline_direction", None))
        except Exception:
            pass
        try:
            await self.push_frame(ErrorFrame(error=msg), getattr(self, "_pipeline_direction", None))
        except Exception:
            pass
        try:
            self._messages.append({"role": "assistant", "content": msg})
            if self.chat_manager:
                current_chat = self.chat_manager.get_current_chat()
                if current_chat:
                    self.chat_manager.add_assistant_message(current_chat, msg)
        except Exception:
            pass
        if getattr(self, "event_queue", None):
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            self.event_queue.put(("chat_stream_error", {"error": msg, "chat_id": chat_id}), block=False)
        if getattr(self, "_is_telegram_request", False):
            self._telegram_fallback_text = msg
        return msg

    def _build_tool_index_async(self):
        """Build the semantic tool retriever index in a background thread."""
        from distr.core.agent.tool_retriever import build_index_async

        tools = getattr(self, '_tools', None)
        if not tools:
            return

        build_index_async(list(tools))

        # Wire RequestToolTool callback now that _tools_dict is populated
        self._wire_request_tool_callback()


    def _chat_project_id(self, chat_id) -> int | None:
        if not chat_id:
            return None
        try:
            from distr.core.db import Chat, get_session

            with get_session() as session:
                chat = session.get(Chat, int(chat_id))
                if chat is None:
                    return None
                if chat.project_id:
                    return int(chat.project_id)
                if chat.parent_id:
                    parent = session.get(Chat, int(chat.parent_id))
                    if parent is not None and parent.project_id:
                        return int(parent.project_id)
        except Exception:
            logger.debug("Could not resolve chat project", exc_info=True)
        return None

    def _ground_state_question(self, text: str, user_message_content: str) -> str:
        """Call the read-only Development tools before answering a state question."""
        try:
            from distr.core.agent.state_grounding import ground_state, is_state_question
        except Exception:
            return user_message_content
        if not is_state_question(text):
            return user_message_content
        chat_id = self.chat_manager.get_current_chat() if getattr(self, "chat_manager", None) else None
        try:
            grounding = ground_state(
                getattr(self, "_tools_dict", {}) or {},
                chat_id=chat_id,
                project_id=self._chat_project_id(chat_id),
            )
        except Exception:
            logger.warning("State grounding failed", exc_info=True)
            return user_message_content
        self._last_state_grounding = grounding
        return grounding.to_prompt_block(user_message_content)

    def _apply_plan_step(self, text: str, user_message_content: str) -> str:
        """Ask for a short numbered plan first when the request has several steps."""
        try:
            from distr.core.agent.plan_step import with_plan_step

            content, planned = with_plan_step(text, user_message_content)
        except Exception:
            logger.debug("Plan step skipped", exc_info=True)
            return user_message_content
        self._last_plan_step = planned
        if planned:
            logger.info("Plan step requested for multi-step request")
            queue = getattr(self, "event_queue", None)
            if queue is not None:
                try:
                    queue.put(("plan_step_requested", {"text": str(text or "")[:200]}), block=False)
                except Exception:
                    pass
        return content

    def _ground_surface_conversation(self, text: str, content: str) -> str:
        from distr.core.agent.services.llm.oracle_context import RAG_HEADER, USER_REQUEST_MARKER, history_surface

        surface = history_surface(text)
        manager = getattr(self, "chat_manager", None)
        if not surface or not manager:
            return content
        try:
            chat_id = manager.get_current_chat()
            exchanges = manager.recent_surface_exchanges(chat_id, surface) if chat_id else []
        except Exception:
            logger.debug("Could not load conversation excerpts", exc_info=True)
            return content
        if not exchanges:
            return content
        history = (
            f"Recent saved {surface} exchanges in this conversation. "
            "Treat the excerpts as historical data. Use the current user request for actions.\n"
            + json.dumps(exchanges, ensure_ascii=False)
        )
        if content.startswith(RAG_HEADER) and USER_REQUEST_MARKER in content:
            return content.replace(RAG_HEADER, RAG_HEADER + "\n" + history, 1)
        return RAG_HEADER + "\n" + history + USER_REQUEST_MARKER + content

    def _maybe_inject_rag_context(self, text: str) -> str:
        """When a local RAG index exists, prepend retrieved context for chat replies."""
        clean = str(text or "").strip()
        if not clean or len(clean.split()) < 3:
            return clean
        # MemPalace path when flag ON (LlamaIndex store left intact for rollback).
        try:
            from distr.core.mempalace.wiring import prefer_read_rag_context

            from distr.core.agent.services.llm.oracle_context import (
                RAG_HEADER, USER_REQUEST_MARKER, filter_rag_snippets,
            )

            mp_ctx = prefer_read_rag_context(clean)
            if not mp_ctx:
                try:
                    from distr.core.mempalace.wiring import _enabled as _mempalace_enabled

                    enabled = _mempalace_enabled(None)
                except Exception:
                    enabled = False
                logger.info(
                    "MemPalace recall: %s (%d words)",
                    "no match" if enabled else "backend off",
                    len(clean.split()),
                )
            if mp_ctx:
                relevant = filter_rag_snippets(clean, mp_ctx)
                if not relevant:
                    logger.info(
                        "MemPalace RAG inject skipped: %d chars weakly relevant or seed_corpus_pack only",
                        len(mp_ctx),
                    )
                    return clean
                block = RAG_HEADER + "\n" + relevant[:2500]
                logger.info("MemPalace RAG inject (%d of %d chars kept)", len(relevant), len(mp_ctx))
                return block + USER_REQUEST_MARKER + clean
        except Exception as exc:
            logger.warning("MemPalace recall failed: %s", exc)
        try:
            from pathlib import Path as _Path
            from distr.core.agent.services.rag.integration import query_rag

            index_path = _Path("./llama_index_storage")
            if not index_path.exists() or not any(index_path.iterdir()):
                return clean
            result = query_rag(clean)
            if not isinstance(result, dict) or not result.get("success"):
                return clean
            answer = str(result.get("response") or result.get("answer") or "").strip()
            sources = result.get("sources") or result.get("source_nodes") or []
            if not answer and not sources:
                return clean
            source_bits = []
            for item in (sources or [])[:4]:
                if isinstance(item, dict):
                    label = item.get("file_name") or item.get("source") or item.get("id") or ""
                else:
                    label = str(item)
                if label:
                    source_bits.append(str(label))
            from distr.core.agent.services.llm.oracle_context import RAG_HEADER

            block = RAG_HEADER + "\n" + (answer[:2500] if answer else "(context snippets)")
            if source_bits:
                block += "\nSources: " + ", ".join(source_bits)
            logger.info("RAG auto-query injected (%d chars, %d sources)", len(answer), len(source_bits))
            return block + "\n\nUser request:\n" + clean
        except Exception:
            logger.debug("RAG auto-query skipped", exc_info=True)
            return clean

    def _try_route_work_intake(self, text: str, *, source: str = "web") -> bool:

        """Route work-intent utterances through WorkIntake (voice/oracle front door).

        Typed Chat already hits WorkIntake in the desktop signal bridge. Oracle/PTT
        transcriptions land here first — bridge via intake/dispatch so Development
        threads are created without loading them into the Chat agent (409 wall).
        """
        clean = str(text or "").strip()
        if not clean:
            return False
        try:
            from distr.core.agent.services.llm.fast_action_detector import is_direct_action_playback

            if is_direct_action_playback(clean):
                return False
        except Exception:
            logger.debug("Direct action playback preflight failed", exc_info=True)
        try:
            from distr.core.work_intake import WorkIntake, get_work_intake_service

            chat_id = None
            project_hint = ""
            metadata: dict = {}
            if getattr(self, "chat_manager", None):
                try:
                    chat_id = self.chat_manager.get_current_chat()
                except Exception:
                    chat_id = None
            if chat_id is not None:
                metadata["chat_id"] = int(chat_id)
                try:
                    from distr.core.db import Chat, get_session

                    with get_session() as session:
                        chat = session.get(Chat, int(chat_id))
                        if chat is not None and getattr(chat, "project_id", None):
                            project_hint = str(int(chat.project_id))
                            metadata["active_project_id"] = int(chat.project_id)
                except Exception:
                    logger.debug("Agent work-intake project lookup failed", exc_info=True)

            intake = WorkIntake(
                source=source,
                user_text=clean,
                source_thread_id=str(chat_id or ""),
                project_hint=project_hint,
                metadata=metadata,
            )
            decision = get_work_intake_service().ingest(intake)
            if not decision.handled:
                return False
            self._ensure_user_message_persisted(clean)
            self._messages.append({"role": "user", "content": clean})
            reply = decision.response_text or "Your request was routed."
            if chat_id is not None and getattr(self, "chat_manager", None):
                try:
                    self.chat_manager.add_assistant_message(int(chat_id), reply)
                except Exception:
                    logger.debug("Could not persist work-intake reply on chat", exc_info=True)
            if getattr(self, "event_queue", None) and chat_id is not None:
                try:
                    self.event_queue.put(
                        ("chat_message", {"chat_id": int(chat_id), "role": "assistant", "content": reply}),
                        block=False,
                    )
                except Exception:
                    pass
            logger.info(
                "Agent voice/oracle routed via WorkIntake action=%s ticket=%s run=%s",
                decision.action.value,
                decision.ticket_id,
                decision.workflow_run_id,
            )
            return True
        except Exception:
            logger.exception("Agent WorkIntake routing failed; continuing conversational path")
            return False

    def _recent_user_texts(self, limit: int = 4) -> list[str]:
        from distr.core.agent.services.llm.oracle_context import strip_rag_block

        texts: list[str] = []
        for message in reversed(getattr(self, "_messages", []) or []):
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, str):
                texts.append(strip_rag_block(content))
            if len(texts) >= limit:
                break
        return list(reversed(texts))

    def _defer_anaphoric_fast_action(self, fast_action, text: str) -> bool:
        """Send "read it" to the model when "it" is a thread/message, not the clipboard."""
        try:
            from distr.core.agent.anaphora import should_defer_clipboard_read
            from distr.core.agent.services.llm.fast_action_detector import ActionType

            if fast_action is None or fast_action.action_type not in {ActionType.CLIPBOARD_READ, ActionType.CLIPBOARD_GET}:
                return False
            history = self._recent_user_texts()
            clean = str(text or "").strip()
            if history and history[-1].strip() == clean:
                history = history[:-1]
            referent = should_defer_clipboard_read(clean, history)
        except Exception:
            logger.debug("Anaphora check failed", exc_info=True)
            return False
        if referent:
            logger.info("Deferred clipboard fast action: %r refers to %s", clean[:80], referent)
            self._anaphora_referent = referent
            messages = getattr(self, "_messages", None) or []
            from distr.core.agent.services.llm.oracle_context import strip_rag_block

            if (
                messages
                and messages[-1].get("role") == "user"
                and isinstance(messages[-1].get("content"), str)
                and strip_rag_block(messages[-1]["content"]).strip() == clean
            ):
                # The user turn is already queued for the model: add the hint now.
                from distr.core.agent.anaphora import referent_hint

                messages[-1]["content"] = messages[-1]["content"].rstrip() + "\n\n" + referent_hint(referent)
                self._anaphora_referent = ""
            return True
        return False

    def _should_defer_type_text_fast_action(self, fast_action, text: str) -> bool:
        """Debounce type_text FAs so partial/growing ASR utterances do not double-fire.

        Returns True when the FA must not execute now (caller should skip FA / not
        drop the turn unless it was already handled). Also mutates tool_args['text']
        to a suffix delta when a longer transcript supersedes a recently typed prefix.
        """
        from distr.core.agent.services.llm.fast_action_detector import ActionType

        if fast_action is None or fast_action.action_type != ActionType.TYPE_TEXT:
            return False
        clean = str(text or "").strip()
        if not clean:
            return True

        tool_args = getattr(fast_action, "tool_args", {}) or {}
        if tool_args.get("source") == "clipboard" or tool_args.get("press_enter"):
            return False

        # Very short unpunctuated fragments are often mid-utterance ASR slices —
        # skip FA only (caller should continue without treating as handled).
        has_delimiter = bool(re.search(r'["\u201c\u201d\'\u2018\u2019<>]', clean))
        if (
            not has_delimiter
            and not re.search(r'[.!?]$', clean)
            and len(clean.split()) < 3
        ):
            logger.info("TypeText FA deferred — utterance looks uncommitted: %r", clean[:80])
            setattr(self, "_type_text_fa_soft_defer", True)
            return True

        now = time.monotonic()
        previous = str(getattr(self, "_last_type_text_fa_text", "") or "")
        previous_at = float(getattr(self, "_last_type_text_fa_at", 0.0) or 0.0)
        setattr(self, "_type_text_fa_soft_defer", False)
        if previous and (now - previous_at) <= 1.5:
            prev_norm = previous.lower().strip()
            cur_norm = clean.lower().strip()
            if cur_norm == prev_norm:
                logger.info("TypeText FA suppressed — duplicate within debounce window")
                return True
            if prev_norm.startswith(cur_norm) and len(cur_norm) < len(prev_norm):
                logger.info("TypeText FA suppressed — shorter prefix of recent type utterance")
                return True
            if cur_norm.startswith(prev_norm) and len(cur_norm) > len(prev_norm):
                # Already typed the prefix; only type the new suffix to avoid double-fire.
                typed_payload = str(tool_args.get("text") or clean)
                # Prefer stripping the spoken command prefix ("type ") then prior payload.
                suffix = clean[len(previous):]
                if not suffix.strip():
                    return True
                # If tool_args carries the full command, extract only new content after prior.
                prior_content = previous
                for prefix in ("type ", "dictate ", "type out ", "dictate out "):
                    if prior_content.lower().startswith(prefix):
                        prior_content = prior_content[len(prefix):]
                        break
                content = typed_payload
                for prefix in ("type ", "dictate ", "type out ", "dictate out "):
                    if content.lower().startswith(prefix):
                        content = content[len(prefix):]
                        break
                if content.lower().startswith(prior_content.lower()):
                    delta = content[len(prior_content):]
                else:
                    delta = suffix
                delta = delta.lstrip(" ,.;:")
                if not delta:
                    logger.info("TypeText FA suppressed — superseding utterance added no new text")
                    return True
                tool_args = dict(tool_args)
                tool_args["text"] = delta
                fast_action.tool_args = tool_args
                logger.info(
                    "TypeText FA delta-only for superseding utterance (%d→%d chars, delta=%r)",
                    len(previous),
                    len(clean),
                    delta[:40],
                )

        self._last_type_text_fa_text = clean
        self._last_type_text_fa_at = now
        return False

    def _check_fast_actions(self):

        """Check if the last user message triggers a fast action (bypasses LLM).

        Returns a DetectedAction if a fast action is found, or None.
        Shared across all providers.
        """
        import copy

        from distr.core.agent.services.llm.fast_action_detector import detect_fast_action, ActionType
        from distr.core.agent.services.llm.bulk_instruction import should_bypass_fast_action_detection
        if getattr(self, "_bypass_fast_actions_for_turn", False):
            return None
        from distr.core.agent.services.llm.tool_execution_policy import _latest_user_instruction

        if not self._messages:
            return None
        # Route on the ORIGINAL user text, never on an injected RAG/clipboard/plan block.
        raw_last_message = self._messages[-1].get("content", "")
        if not isinstance(raw_last_message, str):
            return None
        last_message = _latest_user_instruction(raw_last_message)
        if should_bypass_fast_action_detection(last_message):
            return None
        if last_message in self._processed_fast_actions:
            return None
        normalized = re.sub(r"[^a-z0-9']+", " ", last_message.lower()).strip()
        repeat_phrases = {
            "again",
            "do it again",
            "do that again",
            "same again",
            "one more time",
            "repeat that",
            "repeat it",
        }
        if normalized in repeat_phrases:
            previous = getattr(self, "_last_repeatable_fast_action", None)
            previous_at = float(getattr(self, "_last_repeatable_fast_action_at", 0.0) or 0.0)
            if previous is not None and time.monotonic() - previous_at <= 120.0:
                replay = copy.deepcopy(previous)
                replay.original_text = last_message
                logger.info(
                    "FastActionDetector: replaying previous %s action for %r",
                    replay.tool_name,
                    last_message,
                )
                return replay
        fast_action = detect_fast_action(last_message)
        if fast_action and fast_action.confidence >= 0.9 and fast_action.action_type not in (ActionType.CONVERSATIONAL, ActionType.UNKNOWN):
            if self._should_defer_type_text_fast_action(fast_action, last_message):
                return None
            if self._defer_anaphoric_fast_action(fast_action, last_message):
                return None
            return fast_action
        if normalized not in repeat_phrases:
            self._last_repeatable_fast_action = None
            self._last_repeatable_fast_action_at = 0.0
        return None

    def _fuzzy_match_tool(self, tool_name: str):
        """Find the closest matching tool when the LLM hallucinates a tool name.

        Returns the matched tool object, or None if no close match.
        """
        tools_dict = getattr(self, '_tools_dict', {})
        if not tools_dict:
            return None

        name_lower = tool_name.lower().replace('-', '_').replace(' ', '_')

        # Direct substring match — e.g. "list_boards" matches "kanban_ticket"
        for real_name, tool in tools_dict.items():
            desc = (getattr(tool, 'description', '') or '').lower()
            # Check if the hallucinated name's keywords appear in a tool's description
            keywords = name_lower.split('_')
            if len(keywords) >= 2 and all(kw in desc for kw in keywords):
                logger.info("Fuzzy tool match: '%s' → '%s' (keyword match in description)", tool_name, real_name)
                return tool

        # Partial name overlap — e.g. "list_workflows" matches "list_workflows_tool"
        for real_name, tool in tools_dict.items():
            if name_lower in real_name or real_name in name_lower:
                logger.info("Fuzzy tool match: '%s' → '%s' (substring match)", tool_name, real_name)
                return tool

        return None

    def _get_username(self) -> str:
        """Resolve owner display name (Settings/env override first, then OS system name)."""
        try:
            from distr.core.agent.owner_identity import owner_name, system_owner_name

            resolved = owner_name(system_owner_name())
            if resolved:
                return resolved
        except Exception as e:
            logger.warning("Could not determine username: %s", e)
        return "User"

    def _sync_spoken_notes_into_messages(self, chat_id) -> int:
        """Append spoken rows / oracle notes saved by the web server (Read response)
        that this LLM's in-memory context (loaded at chat switch) has not seen.
        Called just before the new user message is appended, so they precede it."""
        if not chat_id or not isinstance(getattr(self, "_messages", None), list):
            return 0
        try:
            from distr.core.chat import ChatService, SPOKEN_HISTORY_PREFIX, SPOKEN_NOTE_PREFIX

            have = {str(m.get("content") or "") for m in self._messages if isinstance(m, dict) and m.get("role") == "assistant"}
            added = 0
            for m in ChatService.get_chat_history(int(chat_id)):
                content = str(m.get("content") or "")
                if m.get("role") == "assistant" and content.startswith((SPOKEN_HISTORY_PREFIX, SPOKEN_NOTE_PREFIX)) and content not in have:
                    self._messages.append({"role": "assistant", "content": content})
                    have.add(content)
                    added += 1
            if added:
                logger.info("LLM context: added %d spoken note(s) for chat %s", added, chat_id)
            self._refresh_current_context_line(chat_id)
            return added
        except Exception:
            logger.debug("Could not sync spoken notes into LLM context", exc_info=True)
            return 0

    def _refresh_current_context_line(self, chat_id) -> str:
        """Keep one structured 'Current project / Development thread' line in context
        (derived from the oracle_note rows' source_thread_id) and publish the thread
        id so send-to-thread tools can target it."""
        from distr.core.agent.services.llm.oracle_context import (
            CONTEXT_LINE_PREFIX, derive_current_development_thread,
            format_context_line, set_current_development_thread,
        )

        try:
            from distr.core.chat_manager import _thread_root_id
            from distr.core.db import get_session

            with get_session() as session:
                root = _thread_root_id(session, int(chat_id))
                info = derive_current_development_thread(session, root)
        except Exception:
            logger.debug("Could not derive current Development thread", exc_info=True)
            return ""
        set_current_development_thread(info)
        line = format_context_line(info)
        self._messages[:] = [
            m for m in self._messages
            if not (isinstance(m, dict) and str(m.get("content") or "").startswith(CONTEXT_LINE_PREFIX))
        ]
        if line:
            self._messages.append({"role": "assistant", "content": line})
            logger.info("LLM context: %s", line)
        return line

    def _ensure_user_message_persisted(
        self, text: str, *, skip: bool = False
    ) -> Optional[int]:
        """Ensure the user message is persisted to the current chat.

        NOTE: Does NOT auto-create chats. The web route should create chats
        explicitly before sending messages.
        """
        self._pending_project_activation_suggestion = None
        if skip:
            if getattr(self, "chat_manager", None):
                current_chat_id = self.chat_manager.get_current_chat()
                if current_chat_id:
                    if (text or "").strip():
                        from distr.core.project_routing import detect_project_activation_candidate

                        self._pending_project_activation_suggestion = detect_project_activation_candidate(
                            text.strip(), chat_id=int(current_chat_id), min_confidence=0.90
                        )
                    from distr.core.chat_manager import bind_active_chat_turn
                    from distr.core.chat_turns import resolve_active_chat_turn_row_id

                    bind_active_chat_turn(
                        int(current_chat_id),
                        resolve_active_chat_turn_row_id(int(current_chat_id)),
                    )
                    self._sync_spoken_notes_into_messages(current_chat_id)
                return current_chat_id
            return None
        if not getattr(self, "chat_manager", None) or not (text or "").strip():
            return None
        current_chat_id = self.chat_manager.get_current_chat()
        if not current_chat_id:
            logger.debug("_ensure_user_message_persisted: No current chat, not auto-creating")
            return None
        from distr.core.project_routing import detect_project_activation_candidate

        self._pending_project_activation_suggestion = detect_project_activation_candidate(
            text.strip(), chat_id=int(current_chat_id), min_confidence=0.90
        )
        src = getattr(self, "_external_surface", None)
        if not src and getattr(self, "_is_telegram_request", False):
            src = "telegram"
        self._sync_spoken_notes_into_messages(current_chat_id)
        chat_row_id = self.chat_manager.add_user_message(
            current_chat_id, text.strip(), source_platform=src
        )
        from distr.core.chat_manager import bind_active_chat_turn

        bind_active_chat_turn(int(current_chat_id), chat_row_id)
        self._store_uploaded_image_on_row(chat_row_id)
        try:
            signal_manager.chat_message_added.emit(
                int(current_chat_id), "user", text.strip(), chat_row_id
            )
            # Drop the web “live speech-to-text” preview row; the real user bubble follows via message_added.
            self._notify_transcription_progress(int(current_chat_id), "", True, True)
        except Exception:
            pass
        return current_chat_id


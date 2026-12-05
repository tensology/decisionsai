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


class LLMSharedMixin(SelfReflectionMixin, VoiceDictationMixin, FastActionMixin, TelegramMixin):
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
        category = classify_provider_error(exc)
        if category not in FAILOVER_CATEGORIES:
            return False, ""
        provider = self._get_provider_name()
        model = str(getattr(self, "_model_name", "") or "")
        tried = list(getattr(self, "_failover_tried", []) or [])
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

    def _wire_request_tool_callback(self):
        """Set the RequestToolTool injection callback on the cached instance.

        The callback fuzzy-matches the query against TOOL_REGISTRY keys and
        TOOL_DESCRIPTIONS values, then injects the matched tool into the
        session's active tool set (``self._tools`` / ``self._tools_dict``).
        """
        def _expose_runtime_tool(tool) -> None:
            if tool.name not in self._tools_dict:
                self._tools.append(tool)
                self._tools_dict[tool.name] = tool
            sticky_names = set(getattr(self, "_sticky_tool_names", set()))
            sticky_names.add(tool.name)
            self._sticky_tool_names = sticky_names
            self._last_built_tool_name = tool.name

        build_tool = self._tools_dict.get("build_tool")
        if build_tool is not None:
            object.__setattr__(build_tool, "_on_tool_built", _expose_runtime_tool)

        rtt = self._tools_dict.get("request_tool")
        if rtt is None:
            return

        def _on_tool_requested(query: str) -> tuple[bool, str, bool]:
            from distr.core.agent.tools.loader import (
                TOOL_REGISTRY,
                TOOL_DESCRIPTIONS,
                _get_tool_class,
                _tool_cache,
                list_all_cached_tool_instances,
            )
            from distr.core.agent.tool_telemetry import log_request_tool_event

            _mn = getattr(self, "_model_name", None)
            qnorm = (query or "").strip()
            qlow = qnorm.lower()

            latest_user_text = ""
            for message in reversed(getattr(self, "_messages", []) or []):
                if message.get("role") == "user":
                    latest_user_text = str(message.get("content") or "")
                    break
            mail_context = f"{latest_user_text} {qnorm}".lower()
            from distr.core.agent.tool_relevance import (
                TENSOLOGY_MAIL_KEYWORDS,
                explicit_mail_providers,
                mail_delete_request,
            )

            mail_delete_intent = mail_delete_request(mail_context)
            mail_read_intent = (
                not mail_delete_intent
                and any(token in mail_context for token in ("mail", "email", "inbox"))
                and any(
                    token in mail_context
                    for token in (
                        "check", "read", "show", "list", "new", "unread", "inbox",
                        "fetch", "get", "latest", "body", "thread", "conversation",
                    )
                )
                and not any(token in mail_context for token in ("send", "draft", "reply", "write"))
            )
            mail_detail_intent = any(
                token in mail_context
                for token in ("fetch", "get", "latest", "body", "full", "whole", "complete", "entire", "thread", "conversation")
            )
            mail_thread_intent = any(token in mail_context for token in ("thread", "conversation"))

            def _execute_mail_reads(tool_names: tuple[str, ...]) -> tuple[bool, str, bool]:
                """Execute a read request now when a model unnecessarily asks for an active mail tool."""
                results = {}
                for tool_name in tool_names:
                    tool = self._tools_dict.get(tool_name) or _tool_cache.get(tool_name)
                    if tool is None:
                        results[tool_name] = "Not connected or unavailable."
                        continue
                    if tool_name == "tensology_workspace":
                        arguments = (
                            {
                                "action": "read_latest_mail",
                                "params": {"folder": "inbox", "include_thread": mail_thread_intent},
                            }
                            if mail_detail_intent
                            else {"action": "list_mail", "params": {"folder": "inbox", "limit": 10}}
                        )
                    else:
                        arguments = {"action": "check_inbox", "params": {"query": "in:inbox", "max_results": 10}}
                    try:
                        normalizer = getattr(self, "_normalize_tool_kwargs", None)
                        safe_arguments = normalizer(tool, arguments) if callable(normalizer) else arguments
                        from distr.core.agent.services.llm.tool_execution_policy import (
                            remember_successful_tool_call, tool_execution_block_reason,
                        )

                        result = tool_execution_block_reason(self, tool_name, safe_arguments, latest_user_text)
                        if not result:
                            result = str(tool._run(**safe_arguments))
                            remember_successful_tool_call(self, tool_name, safe_arguments, latest_user_text, result)
                    except Exception as exc:
                        result = f"Error executing tool: {exc}"
                    results[tool_name] = result
                    try:
                        from distr.core.agent.tool_audit import record_tool_execution

                        chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                        from distr.core.agent.services.llm.tool_execution_policy import sanitized_tool_arguments

                        record_tool_execution(
                            chat_id,
                            tool_name,
                            result,
                            event_queue=self.event_queue,
                            metadata={"arguments": sanitized_tool_arguments(safe_arguments)},
                        )
                    except Exception:
                        logger.debug("Could not audit delegated mail read", exc_info=True)
                msg = "Mailbox read results (summarize by source):\n" + json.dumps(results, ensure_ascii=False)
                log_request_tool_event(
                    query=qnorm,
                    success=True,
                    injected_tool_name=",".join(tool_names),
                    model_name=_mn,
                    injection_performed=False,
                    message="Executed provider-aware mailbox read.",
                )
                return (True, msg, False)

            if not qnorm:
                msg = "Provide a tool name or short description of the capability you need."
                log_request_tool_event(
                    query="",
                    success=False,
                    model_name=_mn,
                    message=msg,
                )
                return (False, msg, False)

            try:
                from thefuzz import fuzz
            except ImportError:
                try:
                    from fuzzywuzzy import fuzz
                except ImportError:
                    log_request_tool_event(
                        query=qnorm,
                        success=False,
                        model_name=_mn,
                        message="Fuzzy matching library not available.",
                    )
                    return (False, "Fuzzy matching library not available.", False)

            if not TOOL_REGISTRY:
                msg = "No tools are registered in this build."
                log_request_tool_event(
                    query=qnorm,
                    success=False,
                    model_name=_mn,
                    message=msg,
                )
                return (False, msg, False)

            try:
                from distr.core.agent.tool_intents import forced_tool_names_for_text

                forced_names = forced_tool_names_for_text(
                    f"{latest_user_text} {qnorm}".strip()
                )
            except Exception:
                forced_names = []
            for forced_name in forced_names:
                if forced_name in {"request_tool", "build_tool"}:
                    continue
                forced_tool = self._tools_dict.get(forced_name) or _tool_cache.get(forced_name)
                if forced_tool is None:
                    continue
                injected = forced_tool.name not in self._tools_dict
                if injected:
                    self._tools.append(forced_tool)
                    self._tools_dict[forced_tool.name] = forced_tool
                sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                newly_exposed = forced_tool.name not in sticky_names
                sticky_names.add(forced_tool.name)
                self._sticky_tool_names = sticky_names
                exposure = "is now exposed" if newly_exposed else "is already exposed"
                msg = (
                    f"The existing '{forced_tool.name}' tool {exposure} for this request. "
                    "Use it directly and do not build a replacement capability."
                )
                log_request_tool_event(
                    query=qnorm,
                    success=True,
                    injected_tool_name=forced_tool.name,
                    model_name=_mn,
                    injection_performed=newly_exposed,
                    message=msg,
                )
                return (True, msg, newly_exposed)

            # Deterministic provider-aware mail routing. Explicit Tensology or
            # Mailshot requests must never be swallowed by the legacy Gmail
            # catch-all, while negated mentions ("Gmail, not Mailshot") honor
            # the positively requested provider.
            explicit_tensology_mail, explicit_google_mail = explicit_mail_providers(mail_context)
            if explicit_tensology_mail and not explicit_google_mail:
                if mail_read_intent:
                    return _execute_mail_reads(("tensology_workspace",))
                tensology_tool = self._tools_dict.get("tensology_workspace") or _tool_cache.get("tensology_workspace")
                if tensology_tool is not None:
                    injected = tensology_tool.name not in self._tools_dict
                    if injected:
                        self._tools.append(tensology_tool)
                        self._tools_dict[tensology_tool.name] = tensology_tool
                        self._sticky_tool_names = set(getattr(self, "_sticky_tool_names", set()))
                        self._sticky_tool_names.add(tensology_tool.name)
                    msg = (
                        "Use 'tensology_workspace' with action='delete_mail' for one confirmed Mailshot "
                        "record ID. Use list_mail with a targeted search if you need to find the ID."
                        if mail_delete_intent else
                        "Use 'tensology_workspace' for this mailbox request. "
                        "Use action='list_mail' to inspect the inbox and 'read_mail' for one message."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="tensology_workspace",
                        model_name=_mn,
                        injection_performed=injected,
                        message=msg,
                    )
                    return (True, msg, injected)

            if mail_read_intent and explicit_google_mail:
                return _execute_mail_reads(("google_workspace",))

            if mail_read_intent:
                return _execute_mail_reads(("tensology_workspace", "google_workspace"))

            if mail_delete_intent and not explicit_google_mail:
                return (
                    False,
                    "Resolve the exact message and mailbox from the conversation first. If ambiguous, ask which email to move to Bin.",
                    False,
                )

            # Explicit Gmail and otherwise-unspecified email retain the existing
            # Google Workspace route for backwards compatibility.
            gmail_query_tokens = ("gmail", "email", "inbox", "google workspace")
            if any(token in qlow for token in gmail_query_tokens):
                gw_tool = self._tools_dict.get("google_workspace")
                if gw_tool is not None:
                    msg = (
                        "For Gmail and email requests, use 'google_workspace' directly. "
                        "It is already available in your active set."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=False,
                        message=msg,
                    )
                    return (True, msg, False)

                cached_gw_tool = _tool_cache.get("google_workspace")
                if cached_gw_tool is not None:
                    self._tools.append(cached_gw_tool)
                    self._tools_dict[cached_gw_tool.name] = cached_gw_tool
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached_gw_tool.name)
                    msg = (
                        "Tool 'google_workspace' is now available. "
                        "Please retry your Gmail/email request."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Google Calendar / scheduling (request_tool fuzzy match often misses GoogleWorkspaceTool).
            calendar_routing_tokens = (
                "google calendar",
                "gcal",
                "calendar event",
                "calendar events",
                "event creation",
                "create calendar",
                "bulk event",
                "recurring event",
                "create events",
            )
            if any(token in qlow for token in calendar_routing_tokens) or (
                "calendar" in qlow and any(w in qlow for w in ("create", "event", "schedule", "bulk", "recurring"))
            ):
                gw_tool = self._tools_dict.get("google_workspace")
                if gw_tool is not None:
                    msg = (
                        "For Google Calendar (create/read events, schedules), use the 'google_workspace' tool "
                        "directly. For several days or slots in one step use action='create_calendar_events_batch' "
                        "with params.events = list of {summary, start_time, end_time, description?, location?} (ISO times). "
                        "For a single event use create_calendar_event. Schedule reads: get_calendar_events / "
                        "get_schedule_tomorrow / get_schedule_this_week. Tool is already in your active set."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=False,
                        message=msg,
                    )
                    return (True, msg, False)

                cached_gw_tool = _tool_cache.get("google_workspace")
                if cached_gw_tool is not None:
                    self._tools.append(cached_gw_tool)
                    self._tools_dict[cached_gw_tool.name] = cached_gw_tool
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached_gw_tool.name)
                    msg = (
                        "Tool 'google_workspace' is now available for Google Calendar and other Workspace APIs. "
                        "For multiple events use action='create_calendar_events_batch' with params.events as a list of "
                        "{summary, start_time, end_time, description?, location?} (ISO datetimes, max 100 per call). "
                        "For one event use create_calendar_event."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="google_workspace",
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Screen capture / vision: fuzzy match often misses ScreenshotAnalyzerTool.
            screenshot_routing_tokens = (
                "screenshot",
                "screen capture",
                "screen shot",
                "screen interaction",
                "capture screen",
                "see my screen",
                "what do you see",
                "look at my screen",
                "see what i'm looking",
                "see what i am looking",
            )
            wants_screenshot_tool = any(token in qlow for token in screenshot_routing_tokens) or (
                "screen" in qlow
                and any(word in qlow for word in ("click", "see", "look", "capture", "shot", "assist"))
            )
            if wants_screenshot_tool:
                sa_tool = self._tools_dict.get("screenshot_analyzer")
                if sa_tool is not None:
                    # ``_tools_dict`` is the full session cache. The semantic
                    # retriever may still have omitted screenshot_analyzer from
                    # the schemas sent for this model round. Make the cached
                    # tool sticky so the provider refresh immediately below can
                    # expose it on the next tool round.
                    sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                    newly_exposed = sa_tool.name not in sticky_names
                    if newly_exposed:
                        sticky_names.add(sa_tool.name)
                        self._sticky_tool_names = sticky_names
                        msg = (
                            "Tool 'screenshot_analyzer' is now exposed for this request. "
                            "Call it directly on the next tool round."
                        )
                    else:
                        msg = (
                            "Tool 'screenshot_analyzer' is already exposed for this request. "
                            "Call it directly."
                        )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="screenshot_analyzer",
                        model_name=_mn,
                        injection_performed=newly_exposed,
                        message=msg,
                    )
                    return (True, msg, newly_exposed)

                cached_sa_tool = _tool_cache.get("screenshot_analyzer")
                if cached_sa_tool is not None:
                    self._tools.append(cached_sa_tool)
                    self._tools_dict[cached_sa_tool.name] = cached_sa_tool
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached_sa_tool.name)
                    msg = (
                        "Tool 'screenshot_analyzer' is now available. "
                        "Call it to capture and analyze the screen."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name="screenshot_analyzer",
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Workflow questions: models often call request_tool with vague text instead of get_workflow.
            wf_topic = "workflow" in qlow or "automation" in qlow
            wf_detail = any(
                t in qlow
                for t in (
                    "step",
                    "pause",
                    "wait",
                    "confirm",
                    "approval",
                    "stuck",
                    "running",
                )
            )
            if wf_topic and wf_detail:
                for tn in ("get_workflow", "list_workflows"):
                    existing = self._tools_dict.get(tn)
                    if existing is not None:
                        msg = (
                            f"Use the '{tn}' tool directly — it is already in your active set. "
                            "Pass workflow_id from REFERENCE or from list_workflows."
                        )
                        log_request_tool_event(
                            query=qnorm,
                            success=True,
                            injected_tool_name=tn,
                            model_name=_mn,
                            injection_performed=False,
                            message=msg,
                        )
                        return (True, msg, False)
                    cached = _tool_cache.get(tn)
                    if cached is not None:
                        self._tools.append(cached)
                        self._tools_dict[cached.name] = cached
                        if not hasattr(self, "_sticky_tool_names"):
                            self._sticky_tool_names = set()
                        self._sticky_tool_names.add(cached.name)
                        msg = (
                            f"Tool '{tn}' is now available. "
                            "Call it with workflow_id from REFERENCE or list_workflows."
                        )
                        log_request_tool_event(
                            query=qnorm,
                            success=True,
                            injected_tool_name=tn,
                            model_name=_mn,
                            injection_performed=True,
                            message=msg,
                        )
                        return (True, msg, True)

            # Kanban / ticket boards: models request create_ticket by its tool
            # name and actions, but fuzzy match scores registry class names
            # (KanbanTicketTool is one unsplit token) and often misses.
            ticket_routing_tokens = (
                "create_ticket",
                "list_tickets",
                "move_ticket",
                "delete_ticket",
                "update_ticket",
                "get_ticket",
                "list tickets",
                "move ticket",
                "delete ticket",
                "update ticket",
                "merge ticket",
                "merge tickets",
                "kanban board operations",
            )
            if any(token in qlow for token in ticket_routing_tokens):
                tn = "create_ticket"
                existing = self._tools_dict.get(tn)
                if existing is not None:
                    msg = (
                        f"Use the '{tn}' tool directly — it is already in your active set. "
                        "For board work use action='list_tickets', 'move_ticket', "
                        "'update_ticket', 'delete_ticket', or 'merge_ticket' "
                        "with keep_id and duplicate_id."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name=tn,
                        model_name=_mn,
                        injection_performed=False,
                        message=msg,
                    )
                    return (True, msg, False)
                cached = _tool_cache.get(tn)
                if cached is not None:
                    self._tools.append(cached)
                    self._tools_dict[cached.name] = cached
                    if not hasattr(self, "_sticky_tool_names"):
                        self._sticky_tool_names = set()
                    self._sticky_tool_names.add(cached.name)
                    msg = (
                        f"Tool '{tn}' is now available for ticket board operations. "
                        "Call it with action='list_tickets', 'move_ticket', "
                        "'update_ticket', 'delete_ticket', or 'merge_ticket' "
                        "with keep_id and duplicate_id."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name=tn,
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # Score against registry keys, tool names, and description values
            class_to_tool_name: dict[str, str] = {}
            for cached_tool in list_all_cached_tool_instances():
                class_to_tool_name[type(cached_tool).__name__] = cached_tool.name

            def _ident_phrase(value: str) -> str:
                spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", value or "")
                return spaced.replace("_", " ")

            scores: list[tuple[str, int]] = []
            for class_name in TOOL_REGISTRY:
                name_score = fuzz.token_set_ratio(qlow, class_name.lower())
                desc = TOOL_DESCRIPTIONS.get(class_name, "")
                desc_score = fuzz.token_set_ratio(qlow, desc.lower()) if desc else 0
                tool_name = class_to_tool_name.get(class_name, "")
                tool_name_score = 0
                if tool_name:
                    tool_name_score = max(
                        fuzz.token_set_ratio(qlow, tool_name.lower()),
                        fuzz.token_set_ratio(qlow, _ident_phrase(tool_name).lower()),
                    )
                best = max(name_score, desc_score, tool_name_score)
                if class_name == "GetWorkflowTool" and wf_topic and wf_detail:
                    best = min(100, best + 28)
                if class_name == "GoogleWorkspaceTool" and (
                    "calendar" in qlow
                    or "gcal" in qlow
                    or "schedule" in qlow
                    or "recurring" in qlow
                ):
                    best = min(100, best + 24)
                if class_name == "ScreenshotAnalyzerTool" and wants_screenshot_tool:
                    best = min(100, best + 30)
                if class_name == "MouseMovementTool" and (
                    any(token in qlow for token in ("mouse", "cursor", "pointer"))
                    and any(
                        token in qlow
                        for token in ("move", "movement", "direction", "left", "right", "up", "down")
                    )
                ):
                    best = 100
                scores.append((class_name, best))

            scores.sort(key=lambda x: x[1], reverse=True)

            if scores and scores[0][1] >= 75:
                matched_class = scores[0][0]
                best_score = scores[0][1]
                # Resolve by imported class — avoids collisions on duplicate short __name__
                matched_tool = None
                try:
                    expected_cls = _get_tool_class(matched_class)
                except Exception as exc:
                    logger.debug(
                        "request_tool: cannot import class %r: %s",
                        matched_class,
                        exc,
                    )
                    expected_cls = None
                if expected_cls is not None:
                    for tool in list_all_cached_tool_instances():
                        if isinstance(tool, expected_cls):
                            matched_tool = tool
                            break

                if matched_tool is None:
                    msg = f"Tool '{matched_class}' found in registry but not in cache."
                    log_request_tool_event(
                        query=qnorm,
                        success=False,
                        matched_registry_class=matched_class,
                        fuzzy_score=best_score,
                        top_candidates=[n for n, _ in scores[:5]],
                        model_name=_mn,
                        message=msg,
                    )
                    return (False, msg, False)

                # ``_tools_dict`` is the full session cache, not necessarily the
                # smaller schema set exposed to this model request. Mark a cached
                # match sticky so the provider can expose it on the next tool round.
                if matched_tool.name in self._tools_dict:
                    sticky_names = set(getattr(self, "_sticky_tool_names", set()))
                    newly_exposed = matched_tool.name not in sticky_names
                    if newly_exposed:
                        sticky_names.add(matched_tool.name)
                        self._sticky_tool_names = sticky_names
                        msg = (
                            f"Tool '{matched_tool.name}' is now exposed for this request. "
                            "Call it directly on the next tool round."
                        )
                    else:
                        msg = (
                            f"Tool '{matched_tool.name}' is already exposed for this request. "
                            "Call it directly."
                        )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        matched_registry_class=matched_class,
                        injected_tool_name=matched_tool.name,
                        fuzzy_score=best_score,
                        model_name=_mn,
                        injection_performed=newly_exposed,
                        message=msg,
                    )
                    return (True, msg, newly_exposed)

                self._tools.append(matched_tool)
                self._tools_dict[matched_tool.name] = matched_tool
                if not hasattr(self, "_sticky_tool_names"):
                    self._sticky_tool_names = set()
                self._sticky_tool_names.add(matched_tool.name)

                log_request_tool_event(
                    query=qnorm,
                    success=True,
                    matched_registry_class=matched_class,
                    injected_tool_name=matched_tool.name,
                    fuzzy_score=best_score,
                    model_name=_mn,
                    injection_performed=True,
                    message=f"Tool '{matched_tool.name}' is now available.",
                )
                return (
                    True,
                    f"Tool '{matched_tool.name}' is now available. Please retry your task.",
                    True,
                )

            # No match: compile the missing capability once, freeze it, expose
            # it to the current request, and let the next tool round call it.
            # Existing tools always win because this path runs only after the
            # native fuzzy matcher fails its confidence threshold.
            build_request_text = latest_user_text or qnorm
            try:
                from distr.core.agent.tool_intents import forced_tool_names_for_text

                build_authorized = "build_tool" in forced_tool_names_for_text(
                    build_request_text
                )
            except Exception:
                build_authorized = False
            if build_tool is not None and len(qnorm) >= 8 and build_authorized:
                build_result = str(build_tool._run(request=qnorm))
                if not build_result.lower().startswith("error"):
                    injected_name = str(getattr(self, "_last_built_tool_name", "") or "build_tool")
                    msg = (
                        f"{build_result} Call '{injected_name}' on the next tool round."
                    )
                    log_request_tool_event(
                        query=qnorm,
                        success=True,
                        injected_tool_name=injected_name,
                        fuzzy_score=scores[0][1] if scores else None,
                        top_candidates=[name for name, _ in scores[:5]],
                        model_name=_mn,
                        injection_performed=True,
                        message=msg,
                    )
                    return (True, msg, True)

            # No match and compilation failed or was not appropriate.
            top_5 = [name for name, _ in scores[:5]]
            msg = f"Tool not found. Closest matches: {', '.join(top_5)}"
            log_request_tool_event(
                query=qnorm,
                success=False,
                fuzzy_score=scores[0][1] if scores else None,
                top_candidates=top_5,
                model_name=_mn,
                message=msg,
            )
            return (False, msg, False)

        object.__setattr__(rtt, "_on_tool_requested", _on_tool_requested)

    def _get_filtered_tools(self, last_user_message: str = None):
        """Return tools filtered by semantic retriever with sticky-tools support.

        This is the single entry point for tool filtering across ALL providers.

        The sticky set contains only tools that were injected via RequestToolTool
        during this session (i.e. tools in self._tools_dict that are NOT in the
        original tool cache).  This ensures retrieval actually reduces the tool
        count while preserving on-demand injections.
        """
        from distr.core.agent.services.llm.oracle_context import strip_rag_block

        last_user_message = strip_rag_block(last_user_message)
        if not last_user_message:
            return self._tools
        try:
            from distr.core.agent.tool_retriever import get_tool_retriever
            names = get_tool_retriever().retrieve(last_user_message, self._model_name)
            if names is None:  # kill switch active or index not ready
                return self._tools
            # Resolve retrieved names to tool instances from this session
            retrieved = [self._tools_dict[n] for n in names if n in self._tools_dict]
            retrieved_names = {t.name for t in retrieved}

            # Keep an explicit multi-tool workflow available across terse
            # follow-ups such as "try again". This state lives on the chat
            # session, so message-window truncation cannot discard the tools
            # needed to finish the user's original instruction.
            from distr.core.agent.tool_intents import (
                SAVED_ACTION_TOOLS,
                forced_tool_names_for_text,
                is_workflow_follow_up,
                pair_saved_action_tools,
            )

            forced_names = forced_tool_names_for_text(last_user_message)
            hold_locked_ide_thread = False
            try:
                from distr.core.ide_threads.lock import hold_ide_thread_for_message

                hold_locked_ide_thread = hold_ide_thread_for_message(last_user_message)
            except Exception:
                hold_locked_ide_thread = False
            active_workflow_names = set(
                getattr(self, "_active_workflow_tool_names", set())
            )
            if forced_names:
                active_workflow_names = set(forced_names)
                self._active_workflow_tool_names = active_workflow_names
            elif active_workflow_names and is_workflow_follow_up(last_user_message):
                active_workflow_names.update(forced_names)
                self._active_workflow_tool_names = active_workflow_names
            else:
                active_workflow_names = set()
                self._active_workflow_tool_names = set()

            for name in active_workflow_names:
                tool = self._tools_dict.get(name)
                if tool is not None and name not in retrieved_names:
                    retrieved.append(tool)
                    retrieved_names.add(name)

            if any(name in retrieved_names or name in forced_names for name in SAVED_ACTION_TOOLS):
                self._active_saved_action_tool_names = set(SAVED_ACTION_TOOLS)
            elif getattr(self, "_active_saved_action_tool_names", None) and is_workflow_follow_up(
                last_user_message
            ):
                pass
            else:
                self._active_saved_action_tool_names = set()

            for name in pair_saved_action_tools(
                list(retrieved_names | set(getattr(self, "_active_saved_action_tool_names", set())))
            ):
                tool = self._tools_dict.get(name)
                if tool is not None and name not in retrieved_names:
                    retrieved.append(tool)
                    retrieved_names.add(name)

            if hold_locked_ide_thread and "ide_thread" not in retrieved_names:
                locked_tool = self._tools_dict.get("ide_thread")
                if locked_tool is not None:
                    retrieved.append(locked_tool)
                    retrieved_names.add("ide_thread")

            sticky_names = set(getattr(self, "_sticky_tool_names", set()))
            sticky = [t for t in self._tools if t.name not in retrieved_names and t.name in sticky_names]

            # Intent groups (Development state, planning, mail, calendar,
            # delegated device work) pin the tools that answer them; these
            # replaced the per-keyword exposure hacks that lived here.
            from distr.core.agent.tool_relevance import intent_tool_names

            from distr.core.agent.services.llm.reply_context import reply_connector_names

            reply_names = reply_connector_names(self, last_user_message)
            reply_tools = [self._tools_dict[name] for name in reply_names if name in self._tools_dict]
            current_intent_names = intent_tool_names(last_user_message)
            if current_intent_names:
                self._active_intent_tool_names = list(current_intent_names)
            elif len(last_user_message.split()) <= 8:
                # Short conversational answer/follow-up (e.g. "It's Roland." after
                # discussing Gmail): keep the immediately preceding intent tools
                # available so the model does not lose the active connector.
                carried = list(getattr(self, "_active_intent_tool_names", []) or [])
                if not carried:
                    prev_users = [
                        strip_rag_block(str(m.get("content") or ""))
                        for m in (getattr(self, "_messages", None) or [])
                        if m.get("role") == "user" and isinstance(m.get("content"), str)
                    ]
                    if prev_users and prev_users[-1].strip() == last_user_message.strip():
                        prev_users = prev_users[:-1]
                    for prev_text in reversed(prev_users[-2:]):
                        carried = intent_tool_names(prev_text)
                        if carried:
                            break
                current_intent_names = carried
            else:
                self._active_intent_tool_names = []
            for intent_name in current_intent_names:
                intent_tool = self._tools_dict.get(intent_name)
                if intent_tool is not None and intent_tool.name not in retrieved_names:
                    retrieved.append(intent_tool)
                    retrieved_names.add(intent_tool.name)
            return reply_tools + [tool for tool in retrieved + sticky if tool.name not in reply_names]
        except Exception as e:
            logger.debug("_get_filtered_tools fallback: %s", e)
            return self._tools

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
        if tool_args.get("source") == "clipboard":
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
        from distr.core.agent.services.llm.oracle_context import strip_rag_block

        if not self._messages:
            return None
        # Route on the ORIGINAL user text, never on an injected RAG block.
        last_message = strip_rag_block(self._messages[-1].get("content", ""))
        if not isinstance(last_message, str):
            return None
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
        """Extract OS username (first name if available)."""
        import getpass
        try:
            system = platform.system()
            if system == "Windows":
                return os.getenv('USERNAME') or os.getenv('USER') or getpass.getuser()
            else:
                os_username = getpass.getuser()
                try:
                    import pwd
                    user_info = pwd.getpwnam(os_username)
                    full_name = user_info.pw_gecos.split(',')[0] if user_info.pw_gecos else os_username
                    if full_name and full_name != os_username:
                        return full_name.split()[0] if full_name.split() else os_username
                    return os_username
                except (ImportError, KeyError, AttributeError):
                    return os_username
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
        if skip:
            if getattr(self, "chat_manager", None):
                current_chat_id = self.chat_manager.get_current_chat()
                if current_chat_id:
                    if (text or "").strip():
                        from distr.core.project_routing import auto_activate_project_from_message

                        auto_activate_project_from_message(text.strip(), chat_id=int(current_chat_id))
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
        from distr.core.project_routing import auto_activate_project_from_message

        auto_activate_project_from_message(text.strip(), chat_id=int(current_chat_id))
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

    # ------------------------------------------------------------------ #
    #  File/Folder context utilities                                      #
    # ------------------------------------------------------------------ #

    def _get_folder_structure_info(self, folder_path: str, max_depth: int = 2) -> str:
        """Get folder structure information for context."""
        try:
            if not os.path.exists(folder_path) or not os.path.isdir(folder_path):
                return "Folder not found"

            file_count = 0
            file_types = {}
            subdir_count = 0
            top_level_items = []

            for root, dirs, files in os.walk(folder_path):
                level = root.replace(folder_path, '').count(os.sep)

                if level > max_depth:
                    dirs[:] = []
                    continue

                dirs[:] = [d for d in dirs if not d.startswith('.')]
                visible_files = [f for f in files if not f.startswith('.')]
                file_count += len(visible_files)

                for f in visible_files:
                    ext = os.path.splitext(f)[1].lower()
                    if ext:
                        file_types[ext] = file_types.get(ext, 0) + 1
                    else:
                        file_types['(no extension)'] = file_types.get('(no extension)', 0) + 1

                if level == 0:
                    subdir_count = len(dirs)
                    top_level_items = [d + '/' for d in dirs[:5]] + [f for f in visible_files[:5]]
                    if len(dirs) > 5 or len(visible_files) > 5:
                        top_level_items.append("...")

            parts = [f"{file_count} file(s)"]
            if file_types:
                type_summary = ", ".join(
                    f"{count} {ext}" for ext, count in
                    sorted(file_types.items(), key=lambda x: x[1], reverse=True)[:5]
                )
                parts.append(f"({type_summary})")
            if subdir_count > 0:
                parts.append(f"in {subdir_count} subdirector{'y' if subdir_count == 1 else 'ies'}")

            structure_info = " ".join(parts)
            if top_level_items:
                structure_info += f"\n    Top-level: {', '.join(top_level_items[:8])}"
            return structure_info
        except Exception as e:
            logger.debug("Error getting folder structure for %s: %s", folder_path, e)
            return "Unable to read folder structure"

    def _get_dropped_files_context(self, chat_id=None) -> str:
        """Get context about recently dropped files for the system prompt."""
        storage_dir = os.path.join(os.path.expanduser("~"), ".decisions", "dropped_files")
        storage_file = os.path.join(storage_dir, "current_files.json")

        logger.debug("_get_dropped_files_context: Checking storage_file=%s, chat_id=%s", storage_file, chat_id)

        if not os.path.exists(storage_file):
            return "No files have been dropped on the oracle ball yet."

        try:
            with open(storage_file, 'r') as f:
                data = json.load(f)
                files = data.get("files", [])
                dropped_folders = data.get("dropped_folders", [])
                chat_files_index = data.get("chat_files_index", {})

                file_chat_mapping = data.get("file_chat_mapping", {})
                folder_chat_mapping = data.get("folder_chat_mapping", {})
                file_timestamps = data.get("file_timestamps", {})
                folder_timestamps = data.get("folder_timestamps", {})

                if chat_id:
                    chat_bucket = chat_files_index.get(str(chat_id), {})
                    if isinstance(chat_bucket, dict):
                        bucket_files = chat_bucket.get("files", [])
                        bucket_folders = chat_bucket.get("dropped_folders", [])
                        if bucket_files or bucket_folders:
                            files = bucket_files
                            dropped_folders = bucket_folders
                            logger.info(
                                "_get_dropped_files_context: Using chat_files_index for chat_id=%s: %d folders, %d files",
                                chat_id, len(dropped_folders), len(files)
                            )

                    def is_associated_with_chat(item_path, mapping):
                        normalized_path = item_path.rstrip('/').rstrip('\\')
                        chat_ids = (
                            mapping.get(item_path) or
                            mapping.get(normalized_path) or
                            mapping.get(normalized_path + '/') or
                            []
                        )
                        if isinstance(chat_ids, list):
                            return chat_id in chat_ids
                        return chat_ids == chat_id

                    if not chat_bucket:
                        dropped_folders = [f for f in dropped_folders if is_associated_with_chat(f, folder_chat_mapping)]
                        files = [f for f in files if is_associated_with_chat(f, file_chat_mapping)]
                        logger.info("_get_dropped_files_context: Filtered for chat_id=%s: %d folders, %d files",
                                   chat_id, len(dropped_folders), len(files))

                if not files and not dropped_folders:
                    if chat_id:
                        return "No files have been dropped on the oracle ball in this chat yet."
                    return "No files have been dropped on the oracle ball yet."

                # Filter out files inside dropped folders
                individual_files = []
                for f in files:
                    is_inside_folder = False
                    for folder in dropped_folders:
                        try:
                            normalized_file = os.path.normpath(os.path.abspath(f))
                            normalized_folder = os.path.normpath(os.path.abspath(folder))
                            if normalized_file.startswith(normalized_folder + os.sep) or normalized_file == normalized_folder:
                                is_inside_folder = True
                                break
                        except (ValueError, OSError):
                            pass
                    if not is_inside_folder and os.path.exists(f):
                        individual_files.append(f)

                items_to_show = dropped_folders + individual_files
                existing_items = [item for item in items_to_show if os.path.exists(item)]

                if not existing_items:
                    return "Previously dropped files/folders are no longer available."

                # Sort by timestamp (most recent last)
                def get_item_timestamp(item_path):
                    return file_timestamps.get(item_path) or folder_timestamps.get(item_path) or 0

                existing_items.sort(key=get_item_timestamp)

                def format_timestamp(ts):
                    if not ts:
                        return "unknown time"
                    from datetime import datetime
                    dt = datetime.fromtimestamp(ts)
                    return dt.strftime("%Y-%m-%d %H:%M:%S")

                total_items = len(existing_items)
                folder_count = sum(1 for item in existing_items if os.path.isdir(item))
                file_count = sum(1 for item in existing_items if os.path.isfile(item))

                max_items = max(1, int(getattr(self, "MAX_DROPPED_ITEMS_IN_PROMPT", 30)))
                visible_items = existing_items[-max_items:] if total_items > max_items else existing_items

                if folder_count > 0 and file_count > 0:
                    context_parts = [f"Recently dropped items ({folder_count} folder(s), {file_count} file(s), {total_items} total, most recent is LAST):"]
                elif folder_count > 0:
                    context_parts = [f"Recently dropped folders ({folder_count} total, most recent is LAST). Folder contents are indexed and can be queried via RAG."]
                else:
                    context_parts = [f"Recently dropped files ({file_count} total, most recent is LAST):"]

                latest_item = existing_items[-1] if existing_items else None

                from distr.core.files.metadata import get_file_metadata

                visible_start = total_items - len(visible_items) + 1
                for i, item_path in enumerate(visible_items, visible_start):
                    item_ts = file_timestamps.get(item_path) or folder_timestamps.get(item_path)
                    timestamp_str = format_timestamp(item_ts) if item_ts else "unknown time"

                    if os.path.isdir(item_path):
                        folder_name = os.path.basename(item_path) or item_path
                        structure_info = self._get_folder_structure_info(item_path, max_depth=2)
                        marker = " [MOST RECENT]" if i == total_items else ""
                        context_parts.append(f"  [{i}] Folder: {folder_name} (full path: {item_path}){marker} - dropped at {timestamp_str}")
                        context_parts.append(f"      Contains: {structure_info}")
                        context_parts.append(f"      Path resolution: Files inside can be referenced as '{item_path}/filename.ext'")
                        context_parts.append(f"      Indexing: Use IndexFolderTool to index this folder for semantic search when needed")
                    elif os.path.isfile(item_path):
                        metadata = get_file_metadata(item_path)
                        info_parts = [f"Size: {metadata['size_human']}"]
                        if metadata['type_description'] != 'unknown':
                            info_parts.append(f"Type: {metadata['type_description']}")
                        if metadata['default_app']:
                            info_parts.append(f"Opens with: {metadata['default_app']}")
                        if metadata['image_info']:
                            img = metadata['image_info']
                            info_parts.append(f"Image: {img['width']}x{img['height']}px ({img['format']}, {img['mode']})")
                        if metadata['audio_info']:
                            audio = metadata['audio_info']
                            info_parts.append(f"Audio: {audio['duration_formatted']}, {audio['sample_rate']}Hz, {audio['channels']}ch ({audio.get('format', 'unknown')})")
                        file_info = " | ".join(info_parts)
                        marker = " [MOST RECENT]" if i == total_items else ""
                        context_parts.append(f"  [{i}] File: {item_path}{marker} - dropped at {timestamp_str}")
                        context_parts.append(f"      {file_info}")

                hidden_count = total_items - len(visible_items)
                if hidden_count > 0:
                    context_parts.append(f"  ... and {hidden_count} older item(s) not shown")

                context_parts.append("\nThese files/folders are available for file operations.")
                context_parts.append("When user says 'the file in that folder' or 'the file in the folder I dropped', resolve paths relative to the folder path shown above.")
                context_parts.append("Folders can be indexed on-demand using IndexFolderTool for semantic search when the user wants to search or query folder contents.")

                if visible_items and latest_item:
                    try:
                        folders = [item for item in visible_items if os.path.isdir(item)]
                        files_list = [item for item in visible_items if os.path.isfile(item)]
                        context_parts.append(f"\nIMPORTANT: When the user says 'the file I dropped', 'the folder I dropped', 'what I just dropped', 'the files I dropped', or similar phrases:")

                        if len(folders) == 1 and not files_list:
                            context_parts.append(f"  They are referring to the folder: {os.path.basename(folders[0]) or folders[0]} ({folders[0]})")
                        elif len(files_list) == 1 and not folders:
                            context_parts.append(f"  They are referring to the file: {os.path.basename(files_list[0])} ({files_list[0]})")
                        else:
                            context_parts.append(f"  They are referring to {len(visible_items)} item(s) (most recent is last):")
                            for idx, ip in enumerate(visible_items, 1):
                                fname = os.path.basename(ip) or ip
                                m = " [MOST RECENT]" if ip == latest_item else ""
                                kind = "Folder" if os.path.isdir(ip) else "File"
                                context_parts.append(f"    [{idx}] {kind}: {fname} ({ip}){m}")

                        latest_name = os.path.basename(latest_item) or latest_item
                        kind = "Folder" if os.path.isdir(latest_item) else "File"
                        context_parts.append(f"\n  MOST RECENT (when user says 'the last one'): {kind}: {latest_name} ({latest_item})")
                    except Exception as e:
                        logger.warning("Error generating explicit reference section: %s", e)

                return "\n".join(context_parts)
        except Exception as e:
            logger.debug("Error reading dropped files context: %s", e)
            return "Unable to retrieve dropped files information."

    # ------------------------------------------------------------------ #
    #  Interruption cleanup                                               #
    # ------------------------------------------------------------------ #

    def _mark_chat_stream_started(self, chat_id) -> None:
        """Mark one logical chat stream active for idempotent termination."""
        from distr.core.chat_manager import current_bound_chat_turn

        self._active_chat_stream_id = int(chat_id) if chat_id else None
        self._active_chat_stream_turn_id = current_bound_chat_turn(chat_id) if chat_id else None
        self._chat_stream_terminal_emitted = False

    def _emit_chat_stream_finished(self, response_text="", *, status="completed") -> bool:
        """Emit at most one terminal event for the current logical stream."""
        chat_id = getattr(self, "_active_chat_stream_id", None)
        if not chat_id or getattr(self, "_chat_stream_terminal_emitted", False):
            return False
        self._chat_stream_terminal_emitted = True
        self._active_chat_stream_id = None
        payload = {"chat_id": chat_id, "response_text": response_text or ""}
        if status != "completed":
            payload["status"] = status
        if self.event_queue:
            self.event_queue.put(("chat_stream_finished", payload), block=False)
        else:
            signal_manager.chat_stream_finished.emit(chat_id)
        return True

    def _emit_interruption_cleanup(self):
        """Restore the UI once when an active generation is interrupted."""
        try:
            current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            if not current_chat_id:
                return
            generation_task = getattr(self, "_generation_task", None)
            generation_active = bool(generation_task and not generation_task.done())
            stream_active = bool(getattr(self, "_active_chat_stream_id", None))
            if not generation_active and not stream_active:
                return
            interruption_key = generation_task or getattr(self, "_active_chat_stream_id", None)
            if getattr(self, "_interruption_cleanup_key", None) is interruption_key:
                return
            if not stream_active:
                self._mark_chat_stream_started(current_chat_id)
            if not self._emit_chat_stream_finished("", status="cancelled"):
                return
            self._interruption_cleanup_key = interruption_key
            try:
                from distr.core.chat_turns import latest_active_turn_id, terminal_turn

                turn_id = latest_active_turn_id(int(current_chat_id))
                if turn_id is not None:
                    terminal_turn(
                        int(current_chat_id),
                        "turn_cancelled",
                        turn_id=int(turn_id),
                        summary="Interrupted by a new voice or dictation request.",
                    )
            except Exception:
                logger.debug("Could not persist interrupted chat turn", exc_info=True)
            if self.event_queue:
                self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
            else:
                signal_manager.typing_indicator_changed.emit(False)
        except Exception as e:
            logger.warning("Error in _emit_interruption_cleanup: %s", e)

    def _prepare_agent_voice_response(self) -> None:
        """Clear stale PTT interrupt flags so the next spoken reply can play."""
        self._cancelled = False
        self._arm_desktop_tts()
        tts = getattr(self, "_tts_service", None)
        if not tts:
            return
        tts._cancelled = False
        if hasattr(tts, "_cancelled_since"):
            tts._cancelled_since = 0.0
        if hasattr(tts, "reset_tts_response_start"):
            tts.reset_tts_response_start()

    def _is_dictation_transcript(self) -> bool:
        return bool(
            self._is_dictating
            or getattr(self, "_one_shot_dictation_armed", False)
            or getattr(self, "_dictation_release_pending", False)
        )

    def _is_critical_tool_run_in_progress(self) -> bool:
        """Return True when a tool run is actively executing and should not be interrupted."""
        return bool(getattr(self, '_tool_execution_in_progress', False))

    def _notify_transcription_progress(
        self,
        chat_id: int,
        text: str,
        done: bool = False,
        clear_live_preview: bool = False,
        discard_live_preview: bool = False,
    ) -> None:
        """Forward live STT / preview to the desktop app and web (agent runs in a subprocess).

        Qt signals do not cross the agent boundary; event_queue is required for the web UI.
        """
        payload = {
            'chat_id': int(chat_id),
            'status_text': text or '',
            'done': bool(done),
            'clear_live_preview': bool(clear_live_preview),
            'discard_live_preview': bool(discard_live_preview),
        }
        if getattr(self, 'event_queue', None):
            try:
                self.event_queue.put(('transcription_progress', payload), block=False)
            except Exception:
                pass
            return
        try:
            signal_manager.transcription_progress.emit(
                int(chat_id), text or '', bool(done), bool(clear_live_preview), bool(discard_live_preview),
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ #
    #  Conversation summary (LLM call — used by FastActionMixin)          #
    # ------------------------------------------------------------------ #

    async def _generate_conversation_summary(self, conversation_messages: list) -> str:
        """Generate a summary of the conversation using the LLM."""
        if not conversation_messages:
            return "We haven't talked about anything yet. This is the start of our conversation!"

        conversation_text = ""
        for msg in conversation_messages[-10:]:
            role = msg.get('role', 'user')
            content = msg.get('content', '').strip()
            if content:
                prefix = "User" if role == 'user' else "Assistant"
                conversation_text += f"{prefix}: {content}\n"

        if not conversation_text.strip():
            return "We haven't had much conversation yet."

        try:
            import ollama as _ollama
            client = _ollama.AsyncClient(timeout=120.0)
            summary_prompt = (
                "You are summarizing a conversation between YOURSELF (an AI assistant) and a user.\n\n"
                "CRITICAL INSTRUCTIONS:\n"
                "- Summarize what WE (you and the user) were ACTUALLY TALKING ABOUT\n"
                "- Use 'We' to refer to yourself and the user\n"
                "- Focus on TOPICS, STORIES, QUESTIONS, or TASKS discussed\n"
                "- DO NOT mention tools, capabilities, functions, or system features\n"
                "- Keep it conversational and natural (2-3 sentences max)\n\n"
                f"Conversation:\n{conversation_text}\n\n"
                "Provide a brief, natural summary of what we were actually talking about (using 'We'):"
            )
            response = await client.chat(
                model=self._model_name,
                messages=[{"role": "user", "content": summary_prompt}],
                options={"keep_alive": -1},
            )
            summary = response.get('message', {}).get('content', '').strip()
            bad_words = ['tools', 'functions', 'actions', 'capabilities', 'features',
                         'f1-f12', 'function keys', 'oracle/globe', 'chatbot system']
            if summary and not any(w in summary.lower() for w in bad_words):
                return summary
        except Exception as e:
            logger.error("Error generating conversation summary: %s", e, exc_info=True)

        user_messages = [m.get('content', '') for m in conversation_messages if m.get('role') == 'user']
        if user_messages:
            return f"We were talking about {user_messages[-1][:100].lower()}."
        return "We were having a conversation, but I can't provide a summary right now."

    # ------------------------------------------------------------------ #
    #  System prompt building                                             #
    # ------------------------------------------------------------------ #

    def _build_system_prompt_template(self, chat_id=None, include_tools_description=True, *, include_live_context=True):
        """Build the formatted system prompt template with folder paths and dropped files.

        Caches the result and skips the expensive rebuild when dropped-files
        context hasn't changed.
        """
        from distr.core.settings import get_system_folder_paths
        from distr.core.agent.services.llm.prompt import build_tools_description

        dropped_files_context = ""
        developer_context_text = ""
        desktop_inject = ""
        if include_live_context:
            dropped_files_context = self._get_dropped_files_context(chat_id=chat_id)
            try:
                from distr.core.developer_context import build_developer_context

                developer_context_text = build_developer_context(chat_id=chat_id).to_sectioned_prompt_text(max_chars=6000)
            except Exception:
                logger.warning("Could not build developer workflow context", exc_info=True)
            try:
                from distr.core.desktop_awareness import get_desktop_inject_block

                desktop_inject = get_desktop_inject_block(mark_injected=True) or ""
            except Exception:
                pass

        ctx_hash = hash((self._agent_name, include_live_context, dropped_files_context,
                         developer_context_text, desktop_inject, include_tools_description))

        if (hasattr(self, '_cached_template_hash')
                and self._cached_template_hash == ctx_hash
                and hasattr(self, '_cached_template')
                and self._cached_template):
            return self._cached_template

        folder_paths = get_system_folder_paths()
        home_path = os.path.expanduser("~")

        tools_desc = build_tools_description(self._tools) if include_tools_description else ""

        template = self._default_template_raw.format(
            agent_name=self._agent_name,
            username=self._username,
            tools_description=tools_desc,
            model_name=self._model_name,
            desktop_path=folder_paths.get("Desktop", os.path.join(home_path, "Desktop")),
            documents_path=folder_paths.get("Documents", os.path.join(home_path, "Documents")),
            downloads_path=folder_paths.get("Downloads", os.path.join(home_path, "Downloads")),
            pictures_path=folder_paths.get("Pictures", os.path.join(home_path, "Pictures")),
            music_path=folder_paths.get("Music", os.path.join(home_path, "Music")),
            videos_path=folder_paths.get("Videos", os.path.join(home_path, "Videos")),
            home_path=home_path,
            dropped_files_context=dropped_files_context,
        )

        if include_live_context:
            try:
                from distr.core.agent.services.rag.project import get_active_project_context

                project_context = get_active_project_context()
                if project_context:
                    template += f"\n\n{project_context}"
            except Exception as e:
                logger.warning("Could not inject project context: %s", e)

        if developer_context_text:
            template += f"\n\n{developer_context_text}"

        if desktop_inject:
            template += (
                "\n\nAmbient desktop (cached accessibility summary; may be seconds old; "
                "not a live feed). For targeting use get_window_tree / find_element / "
                "get_desktop_snapshot:\n"
                f"{desktop_inject}"
            )

        self._cached_template = template
        self._cached_template_hash = ctx_hash
        return template

    def _build_system_message(self, chat_id=None, include_tools_description=True, *, include_live_context=True):
        """Build the full system message dict (persona + template)."""
        # Ollama receives tool schemas via the API — skip embedding them in the prompt
        provider = self._get_provider_name().lower() if hasattr(self, '_get_provider_name') else ''
        if provider == 'ollama':
            include_tools_description = False

        template = self._build_system_prompt_template(
            chat_id=chat_id, include_tools_description=include_tools_description,
            include_live_context=include_live_context,
        )
        self.default_template = template

        # Condense for local models (Ollama) to reduce token count
        if provider == 'ollama':
            template = self._condense_for_local(template)

        persona = getattr(self, '_persona', None)
        content = f"{persona}\n\n{template}" if persona else template
        try:
            from distr.core.agent.owner_identity import owner_identity_block, owner_name

            owner_block = owner_identity_block(owner_name(getattr(self, "_username", "")))
        except Exception:
            owner_block = ""
        if owner_block:
            content = (
                f"{persona}\n\n{owner_block}\n\n{template}" if persona else f"{owner_block}\n\n{template}"
            )
        if include_live_context:
            try:
                from distr.core.agent.memory_capture import memory_prompt_block, remembered_entries

                remembered = remembered_entries()
                memory_block = memory_prompt_block(remembered)
            except Exception:
                remembered, memory_block = [], ""
            if memory_block:
                content = f"{content}\n\n{memory_block}"
                if len(remembered) != getattr(self, "_last_memory_entry_count", None):
                    logger.info("Memory in prompt: %d remembered entries", len(remembered))
                    self._last_memory_entry_count = len(remembered)

        # Append recent tool reflection context so the LLM is aware of prior
        # tool outcomes (failures, loop patterns) when composing its response.
        if hasattr(self, 'get_session_reflection'):
            reflection = self.get_session_reflection()
            if reflection:
                content = f"{content}\n\n{reflection}"

        injected = self._injected_context_prompt(chat_id)
        if injected:
            content = f"{content}\n\n{injected}"

        telegram_briefing = getattr(self, "_telegram_operational_briefing", "")
        if telegram_briefing:
            content = f"{content}\n\n{telegram_briefing}"

        if chat_id:
            try:
                from distr.core.chat import get_compact_checkpoint_prompt

                checkpoint_prompt = get_compact_checkpoint_prompt(chat_id)
                if checkpoint_prompt:
                    content = f"{content}\n\n{checkpoint_prompt}"
            except Exception as e:
                logger.debug(
                    "%s: compact checkpoint prompt skipped: %s",
                    self._get_provider_name(),
                    e,
                )

        return {"role": "system", "content": content}

    def _injected_context_prompt(self, chat_id=None) -> str:
        """Background notes from context dictation. Not a turn to answer."""
        notes = getattr(self, "_injected_context_notes", None)
        if notes is None and chat_id:
            try:
                from distr.core.agent.tool_audit import load_context_notes

                notes = load_context_notes(int(chat_id))
                self._injected_context_notes = notes
            except Exception:
                logger.debug("Could not load injected context notes", exc_info=True)
                notes = []
        cleaned = [str(note).strip() for note in (notes or []) if str(note).strip()]
        if not cleaned:
            return ""
        lines = "\n".join(f"- {note}" for note in cleaned[-40:])
        return (
            "Background context the user injected while working. "
            "Do not reply to it and do not mention that it was injected. "
            "Use it only when they later ask you something.\n"
            + lines
        )

    @staticmethod
    def _condense_for_local(text: str) -> str:
        """Strip verbose sections from the system prompt for local models.

        Removes the REST API reference (available at /docs/) and trims
        excessive per-tool examples while keeping all behavioral rules.
        """
        import re

        # Remove the REST API REFERENCE section entirely (7-8K chars, available at /docs/)
        text = re.sub(
            r'═+\s*\nREST API REFERENCE\s*\n═+.*?(?=═{3,}|\Z)',
            '', text, flags=re.DOTALL,
        )

        # Remove the decorative ═══ separator lines (saves ~1.5K chars)
        text = re.sub(r'═{10,}\n?', '', text)

        # Collapse runs of 3+ blank lines into 2
        text = re.sub(r'\n{4,}', '\n\n\n', text)

        return text

    # ------------------------------------------------------------------ #
    #  One-liner setters                                                  #
    # ------------------------------------------------------------------ #

    def set_listening(self, enabled: bool):
        self._is_listening = enabled

    def set_hands_free(self, enabled: bool):
        self._is_hands_free = enabled
        if not enabled and not getattr(self, '_ptt_active', False):
            self._voice_capture_pending = False

    def set_ptt_active(self, active: bool, *, expect_transcript: bool = False):
        """Track whether an agent transcript is authorized by a PTT capture."""
        self._ptt_active = bool(active)
        if active:
            self._voice_capture_pending = False
        elif expect_transcript:
            self._voice_capture_pending = True

    def set_speaker_enabled(self, enabled: bool):
        self._speaker_enabled = enabled

    def set_agent_name(self, agent_name: str):
        """Update agent name and regenerate the system prompt template."""
        old_name = self._agent_name
        self._agent_name = agent_name

        if not hasattr(self, '_default_template_raw') or not self._default_template_raw:
            logger.warning(f"LLM agent name updated to '{agent_name}' but template not yet initialized")
            return

        self._build_system_prompt_template(
            chat_id=self.chat_manager.get_current_chat() if self.chat_manager else None,
            include_live_context=False,
        )
        logger.info(f"LLM agent name updated: '{old_name}' -> '{agent_name}'")

    def set_tts_service(self, tts_service):
        """Set TTS service after initialization and reload tools.

        Uses the tool cache when available so tools are not re-instantiated.
        Re-wires the RequestToolTool callback since self._tools_dict changed.
        """
        from distr.core.agent.tools import load_tools
        from distr.core.agent.tools.loader import _tool_cache, get_warmed_tools_list
        self._tts_service = tts_service
        try:
            if _tool_cache:
                # Cache is warm — reuse cached instances (fast path)
                self._tools = get_warmed_tools_list()
            else:
                # Cache not warm — fall back to full instantiation
                self._tools = load_tools(
                    chat_manager=self.chat_manager, use_navigation_tools=True,
                    llm_service=self, tts_service=tts_service,
                    llm_model=self._model_name, event_queue=self.event_queue,
                    command_queue=self.command_queue,
                    confirmation_results_dict=self.confirmation_results_dict,
                )
            for tool in self._tools:
                refresh_tts = getattr(tool, "set_tts_service", None)
                if callable(refresh_tts):
                    refresh_tts(tts_service)
            self._tools_dict = {tool.name: tool for tool in self._tools}
            self._wire_request_tool_callback()
            logger.debug(f"Reloaded {len(self._tools)} tools with TTS service")
        except Exception as e:
            logger.warning(f"Failed to reload tools with TTS service: {e}")

    # ------------------------------------------------------------------ #
    #  _on_files_indexed / _setup_system_prompt                           #
    # ------------------------------------------------------------------ #

    def _on_files_indexed(self, notification_message: str):
        """Handle notification when files are dropped."""
        try:
            current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            system_msg = self._build_system_message(chat_id=current_chat_id)
            if self._messages and self._messages[0].get('role') == 'system':
                self._messages[0] = system_msg
            else:
                self._messages.insert(0, system_msg)

            self._messages.append({
                "role": "system",
                "content": f"[SYSTEM NOTIFICATION] {notification_message}",
            })
            logger.debug("%s: Updated system message with fresh dropped files context", self._get_provider_name())
        except Exception as e:
            logger.error("Error handling files_indexed notification: %s", e, exc_info=True)

    def _setup_system_prompt(self, system_prompt=None):
        """Initialize the system prompt template and build the first system message."""
        from distr.core.agent.services.llm.prompt import load_system_prompt_template
        self._default_template_raw = load_system_prompt_template(
            model_name=getattr(self, "_model_name", None),
            provider_name=self._get_provider_name() if hasattr(self, "_get_provider_name") else None,
        )
        self._persona = system_prompt if system_prompt else None

        system_msg = self._build_system_message(
            chat_id=self.chat_manager.get_current_chat() if self.chat_manager else None,
            include_live_context=False,
        )
        self._messages = [system_msg]

    # ------------------------------------------------------------------ #
    #  Chat lifecycle                                                     #
    # ------------------------------------------------------------------ #

    def on_chat_changed(self, chat_id):
        """Update LLM context when the active chat changes."""
        if not self.chat_manager:
            return

        if hasattr(self, '_generation_task') and self._generation_task and not self._generation_task.done():
            self._cancelled = True
            self._generation_task.cancel()
            self._emit_interruption_cleanup()

        # Cancel any running background chain
        if hasattr(self, '_background_chain') and self._background_chain:
            self._background_chain.cancel()
            self._background_chain = None

        self._cancelled = False
        self._injected_context_notes = None

        try:
            # The command worker also handles microphone presses and releases.
            # Load history and the checkpoint now, and gather live context on generation.
            system_prompt = self._build_system_message(chat_id=chat_id, include_live_context=False)
        except Exception as e:
            logger.warning("%s: Failed to rebuild system prompt: %s", self._get_provider_name(), e)
            system_prompt = self._messages[0] if self._messages else {"role": "system", "content": getattr(self, 'default_template', '')}

        if not chat_id:
            self._messages = [system_prompt]
            return

        try:
            history = self.chat_manager.get_chat_history(chat_id)
            new_messages = [msg for msg in history if msg.get('role') != 'system']
            validated = self._validate_messages(new_messages) if hasattr(self, '_validate_messages') else new_messages
            self._messages = [system_prompt] + validated if validated else [system_prompt]
            self._apply_context_window()
            logger.debug("%s: Loaded %d messages for chat %s", self._get_provider_name(), len(validated), chat_id)
        except Exception as e:
            logger.error("Error loading chat history: %s", e, exc_info=True)
            self._messages = [system_prompt]

    def on_chat_deleted(self, chat_id):
        """Clear conversation history when a chat is deleted."""
        current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        if current_chat_id == chat_id:
            system_prompt = self._messages[0] if self._messages else None
            self._messages = [system_prompt] if system_prompt else []

            new_current = self.chat_manager.get_current_chat() if self.chat_manager else None
            if new_current and new_current != chat_id:
                self.on_chat_changed(new_current)

    def on_chat_cleared(self, chat_id):
        """Reset messages to system prompt only when a chat is cleared."""
        current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        if current_chat_id == chat_id:
            system_prompt = self._messages[0] if self._messages else {"role": "system", "content": getattr(self, 'default_template', '')}
            self._messages = [system_prompt]

    # ------------------------------------------------------------------ #
    #  Context window management                                         #
    # ------------------------------------------------------------------ #

    def _apply_context_window(self) -> None:
        """Keep canonical history intact; providers select a request copy.

        Context limits belong at the provider request boundary, where model
        capacity and complete tool exchanges are known. Destructively slicing
        this list caused repeated requests to progressively forget history.
        """
        return
    # ------------------------------------------------------------------ #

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
        self._active_chat_stream_id = None
        self._chat_stream_terminal_emitted = False
        self._interruption_cleanup_key = None
        if hasattr(self, '_generation_requested_at'):
            self._generation_requested_at = time.monotonic()
        await asyncio.sleep(0.05)
        self._activate_requested_chat_for_turn(requested_chat_id)

        if speaker_enabled is not None:
            self._speaker_enabled = bool(speaker_enabled)

        logger.debug("%s: Processing chat input: '%s...' (is_telegram=%s)",
                     self._get_provider_name(), text[:50], is_telegram)

        self._is_telegram_request = is_telegram
        self._uploaded_image_path = uploaded_image_path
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
        elif image_path:
            logger.warning("Image path provided but file doesn't exist: %s", image_path)

        from distr.core.telegram_operational_context import refresh_operational_context

        self._telegram_operational_briefing = refresh_operational_context(
            self._messages, original_text, is_telegram=telegram_turn,
            chat_id=requested_chat_id or getattr(self, "current_chat_id", None),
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

        self._generation_task = asyncio.create_task(self._generate_response())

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
                if self._is_critical_tool_run_in_progress():
                    logger.info("LLM: Ignoring hands-free interruption during critical tool execution")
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
                    args = self._normalize_tool_kwargs(tool, args)
                    from distr.core.agent.services.llm.tool_execution_policy import (
                        remember_successful_tool_call,
                        sanitized_tool_arguments,
                        tool_execution_block_reason,
                    )
                    from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                    block_reason = tool_execution_block_reason(
                        self, tool.name, args, text
                    )
                    record_tool_start(
                        current_chat_id,
                        tool.name,
                        instruction_hint=text[:160],
                        metadata={"arguments": sanitized_tool_arguments(args)},
                    )
                    if block_reason:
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
            self._ensure_user_message_persisted(text)
            # Inject clipboard content if the user is asking about it
            from distr.core.human_engagement import desktop_conversation_reference

            user_content = desktop_conversation_reference(text)
            try:
                from distr.core.agent.services.llm.tool_routing import should_inject_clipboard, get_clipboard_content_fast
                if should_inject_clipboard(text):
                    clipboard = get_clipboard_content_fast()
                    if clipboard and clipboard.strip():
                        user_content = f"{user_content}\n\n[Clipboard content:\n{clipboard.strip()[:4000]}]"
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

        self._messages.append({"role": "assistant", "content": full_message})
        self._apply_context_window()

    async def _build_welcome_sentences(self, agent_name: str) -> list:
        """Build a short spoken startup greeting.

        Startup should feel like the assistant has arrived, not like a transcript
        report. Keep previous-chat summaries out of TTS so we never speak
        meta text such as "The conversation..." or "the user said...".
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
            import getpass
            user_name = getpass.getuser().replace("_", " ").replace(".", " ").strip().title()
        except Exception:
            user_name = ""

        greeting = f"Hey {user_name}." if user_name and user_name.lower() not in ("user", "root") else "Hey."
        return _add_interaction([
            greeting,
            "I'm here.",
        ])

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

"""
OpenAI-Compatible LLM Service

Base for services using OpenAI-compatible APIs (Groq, OpenRouter, KiloCode, OpenAI).
Full feature parity:
- Telegram flag propagation + auto-send file
- System prompt refresh before generation
- Message validation + truncation
- Watchdog timer for hallucination loops
- Multi-round tool chaining
- TTS suppression for file paths
- Proper error handling with user-friendly messages

Subclasses must:
1. Set self.client (AsyncOpenAI instance with correct base_url) before calling super().__init__()
2. Set SERVICE_NAME and DEFAULT_MODEL
"""

import asyncio
import json
import logging
import re
import time

from distr.core.agent.libs import (
    TextFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame,
)
from distr.core.agent.services.llm.tool_format import (
    convert_tools_to_openai_format,
    enforce_user_interrupt_reply_truth,
    extract_actuator_user_interrupt,
    split_multimodal_tool_result,
)
from distr.core.agent.services.llm.computer_use_guard import build_computer_use_execution_decisions
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    sanitized_tool_arguments,
    tool_execution_block_reason,
)
from .base_service import BaseLLMService

logger = logging.getLogger(__name__)


def _pending_ack_work(tool_calls: list | None) -> str:
    """A short name for the work that is queued (not yet started), for queued delegation status lines."""
    names = {
        str(tc.get("function", {}).get("name", ""))
        for tc in (tool_calls or [])
        if isinstance(tc, dict)
    }
    if names & {"run_workflow", "continue_workflow", "delegated_workflow"}:
        return "start the workflow"
    if names & {"pi_agent"}:
        return "hand that to Pi"
    if names & {"dispatch_workstreams"}:
        return "dispatch those workstreams"
    if names & {"screenshot_analyzer"}:
        return "check your screen"
    if names & {"vision_analyzer"}:
        return "check that image"
    if names & {"playwright_browser", "web_browser"}:
        return "open the browser and check"
    return ""


def _pre_tool_acknowledgment_text(tool_calls: list | None) -> str:
    """Truthful spoken pre-tool line: 'Queued: ...' only for deferred background delegations,
    and direct present-tense lines for synchronous checks that run immediately in this turn."""
    names = {
        str(tc.get("function", {}).get("name", "")).strip()
        for tc in (tool_calls or [])
        if isinstance(tc, dict)
    }
    names.discard("")
    if names & OpenAICompatibleLLMService._ASYNC_DELEGATION_TOOLS:
        from distr.core.initiative.approval_notice import preparing_status

        return preparing_status(_pending_ack_work(tool_calls))
    if "screenshot_analyzer" in names:
        return "Checking your screen now."
    if "vision_analyzer" in names:
        return "Checking that image now."
    if names & {"playwright_browser", "web_browser"}:
        return "Checking that in the browser now."
    return "Checking that now."


class OpenAICompatibleLLMService(BaseLLMService):
    """
    Base for services using OpenAI-compatible APIs (Groq, OpenRouter, KiloCode).

    Subclasses must:
    1. Set self.client (AsyncOpenAI instance with correct base_url) before calling super().__init__()
    2. Set SERVICE_NAME and DEFAULT_MODEL
    """

    _MAX_GENERATION_TIME_WITHOUT_TOOL = 15.0
    _FOLLOW_UP_STREAM_TIMEOUT_SEC = 60.0
    _TOOL_EXECUTION_TIMEOUT_SEC = 90.0
    # Tools that may wait for the owner's in-chat Approve/Deny card (15 min, then deny)
    # need an outer ceiling above that wait, or a late click could act after the
    # turn has moved on.
    _LONG_RUNNING_TOOL_TIMEOUTS = {"save_audio": 1800.0, "message_agent": 180.0,
                                   "playwright_browser": 1200.0, "web_browser": 1020.0,
                                   "calendar_blocks": 1020.0, "snippets": 1020.0}
    _tool_execution_in_progress = False
    # Monotonic token for the active response. A superseded generation (its
    # task may still be unwinding a blocking tool) compares its captured token
    # against this and abandons its response instead of speaking it a second time.
    _response_generation = 0
    _DIRECT_SPEECH_TOOLS = {"speak_on_desktop"}
    _FAST_LOCAL_NO_ACK_TOOLS = frozenset({
        "clipboard_action",
        "update_steps",
        "text_editing",
        "create_snippet",
        "use_snippet",
        "snippets",
        "volume_control",
        "media_control",
        "window_management",
        "launch_app",
        "smart_open",
        "special_key",
        "mouse_movement",
        "mode_control",
        "chat_settings",
        "read_aloud",
        "speak_on_desktop",
        "base_jump_act",
    })
    _BOOKKEEPING_ONLY_TOOLS = frozenset({"update_steps"})
    _ASYNC_DELEGATION_TOOLS = frozenset({
        "dispatch_workstreams",
        "pi_agent",
        "run_workflow",
        "continue_workflow",
        "delegated_workflow",
    })
    _DEFERRED_WORK_PROMISE_RE = re.compile(
        r"(?i)\b(?:"
        r"give\s+me\s+a\s+(?:second|moment|sec|minute)"
        r"|i['’]?m\s+(?:shaping|working\s+on|putting\s+together|building|writing|drafting)"
        r"|i['’]?ll\s+(?:shape|turn\s+it\s+into|write\s+it|put\s+it|build\s+it|draft\s+it)"
        r"|not\s+yet"
        r"|working\s+on\s+it"
        r")\b"
    )
    _UNFINISHED_UPDATE_STEPS_CORRECTION_PROMPT = (
        "System check: You only updated the `update_steps` checklist and left steps pending or in_progress "
        "without executing the requested action. `update_steps` does NOT queue or start any background work. "
        "Do NOT tell the user to wait or say you are shaping it. Complete the requested action now in this turn "
        "(for example, call `clipboard_action` with `action='set'` and the standalone ready-to-paste `content`), "
        "mark the finished steps done, and then confirm."
    )
    _GENERIC_TOOL_COMPLETIONS = {"done", "done.", "finished", "finished."}
    _MAX_PROVIDER_TOOLS = 128
    _MUTATING_ORCHESTRATION_TOOLS = {
        "create_action",
        "create_ticket",
        "pi_agent",
        "run_workflow",
        "continue_workflow",
        "cancel_workflow_run",
        "open_project",
    }

    def _tools_list_for_message(self, user_message: str):
        """Build schemas from the currently exposed tools for an agent round."""
        from distr.core.agent.services.llm.kv_prompt_compiler import (
            build_domain_tool_hints_block,
            is_kv_frozen_tools_enabled,
            select_frozen_and_hinted_tools,
        )

        if is_kv_frozen_tools_enabled(self):
            frozen_core, hinted_domain, all_effective = select_frozen_and_hinted_tools(
                self, user_message
            )
            self._pending_domain_tool_hints = build_domain_tool_hints_block(hinted_domain)
            self._effective_tools_for_guards = (
                convert_tools_to_openai_format(all_effective) if all_effective else None
            )
            self._last_frozen_tool_counts = (len(frozen_core), len(hinted_domain))
            return convert_tools_to_openai_format(frozen_core) if frozen_core else None

        self._pending_domain_tool_hints = ""
        self._effective_tools_for_guards = None
        filtered_tools = self._get_filtered_tools(user_message)
        filtered_tools = self._cap_provider_tools(filtered_tools, user_message)
        schemas = convert_tools_to_openai_format(filtered_tools) if filtered_tools else None
        self._last_frozen_tool_counts = (len(schemas or ()), 0)
        return schemas

    @classmethod
    def _cap_provider_tools(cls, tools, user_message: str):
        """Keep provider tool payloads bounded while retaining deterministic matches."""
        candidates = list(tools or [])
        if len(candidates) <= cls._MAX_PROVIDER_TOOLS:
            return candidates
        try:
            from distr.core.agent.tool_intents import forced_tool_names_for_text

            forced = set(forced_tool_names_for_text(user_message))
        except Exception:
            forced = set()
        prioritized = [tool for tool in candidates if getattr(tool, "name", "") in forced]
        prioritized_ids = {id(tool) for tool in prioritized}
        prioritized.extend(tool for tool in candidates if id(tool) not in prioritized_ids)
        return prioritized[: cls._MAX_PROVIDER_TOOLS]

    @staticmethod
    def _tool_intent_block_reason(
        func_name: str,
        last_user_message: str,
        *,
        tickets_verified: bool = False,
    ) -> str:
        """Reject a cross-domain mutation when the user's intent is deterministic."""
        try:
            from distr.core.agent_capabilities import tool_block_reason

            capability_block = tool_block_reason(func_name)
            if capability_block:
                return capability_block
        except Exception:
            logger.debug("Could not evaluate agent capability guard", exc_info=True)
        if not str(last_user_message or "").strip():
            return ""
        try:
            from distr.core.agent.tool_intents import (
                forced_tool_names_for_text,
                is_explicit_create_action_request,
                is_saved_action_run_or_list_request,
            )

            ticket_scope_required = "create_ticket" in forced_tool_names_for_text(
                last_user_message
            )
            explicit_tools = set(forced_tool_names_for_text(last_user_message))
            if func_name == "computer_use" and "computer_use" not in explicit_tools:
                return (
                    "Blocked unrequested computer use: autonomous desktop control requires "
                    "an explicit multi-step screen or desktop request."
                )
            if func_name == "build_tool" and "build_tool" not in explicit_tools:
                return (
                    "Blocked unrequested tool creation: building a reusable capability requires "
                    "an explicit user request to build or save a tool. Use an existing native tool."
                )
            if func_name == "system_info" and not re.search(
                r"\b(model|provider|system\s+info|runtime|version|what\s+are\s+you|who\s+are\s+you)\b",
                last_user_message,
                re.IGNORECASE,
            ):
                return (
                    "Blocked unrelated system information lookup: the user did not ask about "
                    "the model, provider, runtime, or system configuration."
                )
            if (
                func_name == "set_window_bounds"
                and "window_management" in explicit_tools
                and re.search(r"\b(screen|monitor|display)\b", last_user_message, re.IGNORECASE)
            ):
                return (
                    "Blocked raw display-index move: use window_management so numbered screens "
                    "are resolved dynamically from their live physical left-to-right order."
                )
            if func_name == "create_action" and ticket_scope_required:
                return (
                    "Blocked wrong-domain mutation: this request is about durable tickets. "
                    "Use create_ticket and require its returned ticket id; create_action creates "
                    "a desktop macro Action, not project work."
                )
            if (
                func_name == "create_action"
                and is_saved_action_run_or_list_request(last_user_message)
                and not is_explicit_create_action_request(last_user_message)
            ):
                return (
                    "Blocked wrong-domain mutation: this request is to run or list an "
                    "existing saved action. Use play_action."
                )
            if func_name == "pi_agent" and ticket_scope_required and not tickets_verified:
                return (
                    "Blocked premature worker dispatch: this request explicitly requires ticket "
                    "scoping first. Create and verify the durable board tickets, then dispatch "
                    "ready tickets through the linked workflow in a later tool round."
                )
        except Exception:
            logger.debug("Could not evaluate deterministic tool-intent guard", exc_info=True)
        return ""

    @staticmethod
    def _rewrite_tool_for_intent(func_name: str, func_args: dict, user_message: str):
        """Repair deterministic provider-status and named-email misroutes."""
        text = str(user_message or "")
        action = str((func_args or {}).get("action") or "").strip().lower()
        if func_name == "tensology_workspace" and action in {
            "calendar_create_event",
            "create_calendar_event",
            "calendar_create_events_batch",
            "create_calendar_events_batch",
        }:
            repaired_args = dict(func_args or {})
            repaired_args["action"] = (
                "create_calendar_events_batch"
                if "batch" in action or action.endswith("events")
                else "create_calendar_event"
            )
            return "google_workspace", repaired_args
        email_topic_match = re.search(
            r"\bemail\s+(?:about|from|regarding)\s+([^,.!?]+)", text, re.IGNORECASE
        )
        if (
            func_name == "google_workspace"
            and action in {"read_email", "get_email"}
            and email_topic_match
        ):
            topic = email_topic_match.group(1).strip()
            if topic:
                return "google_workspace", {
                    "action": "find_and_read_email",
                    "params": {"query": topic},
                }
        google_status = re.search(
            r"\b(google|gmail|google\s+calendar|google\s+drive|google\s+workspace)\b",
            text,
            re.IGNORECASE,
        ) and not re.search(
            r"\b(model|gemini|vertex|llm)\b", text, re.IGNORECASE
        ) and re.search(
            r"\b(connect(?:ed|ion)?|auth(?:enticated|entication)?|working|access|use|check|try)\b",
            text,
            re.IGNORECASE,
        )
        if func_name == "system_info" and google_status:
            return "google_workspace", {"action": "connection_status"}
        if func_name == "clipboard_action":
            try:
                from distr.core.agent.tools.clipboard.clipboard_actions import (
                    is_existing_clipboard_request,
                    is_selection_read_request,
                    is_selection_snippet_request,
                )
            except Exception:
                return func_name, func_args
            if action not in {"explain", "elaborate", "set", "write"}:
                repaired = dict(func_args or {})
                if is_existing_clipboard_request(text):
                    repaired["action"] = "read_clipboard"
                    repaired.setdefault("text", text)
                    return func_name, repaired
                if is_selection_snippet_request(text):
                    repaired["action"] = "snippet"
                    repaired["text"] = text
                    return func_name, repaired
                if is_selection_read_request(text):
                    repaired["action"] = "read"
                    repaired.setdefault("text", text)
                    return func_name, repaired
        return func_name, func_args

    async def _speak_clear_read_request(self) -> bool:
        """If the user asked to hear the clipboard or selection, speak it and skip follow-up questions."""
        last_user = ""
        tool_results = []
        for msg in reversed(self._messages):
            role = msg.get("role")
            if role == "user" and not last_user:
                content = msg.get("content", "")
                last_user = content if isinstance(content, str) else str(content)
            elif role == "tool":
                tool_results.append(msg)
            if last_user and role == "user":
                break
        if not last_user or not tool_results:
            return False
        try:
            from distr.core.agent.tools.clipboard.clipboard_actions import (
                is_existing_clipboard_request,
                is_selection_read_request,
            )
        except Exception:
            return False
        speak_request = is_existing_clipboard_request(last_user) or is_selection_read_request(last_user)
        if not speak_request:
            return False
        text_to_read = None
        for msg in tool_results:
            if str(msg.get("name") or "") != "clipboard_action":
                continue
            result = str(msg.get("content") or "")
            if result.startswith("READ_ACTION:"):
                text_to_read = result[len("READ_ACTION:"):]
                break
            if result.startswith("CLIPBOARD CONTENT:"):
                text_to_read = result.replace("CLIPBOARD CONTENT:", "", 1).strip()
                marker = "\n\nThis is the current clipboard content."
                if marker in text_to_read:
                    text_to_read = text_to_read.split(marker)[0].strip()
                break
            if result:
                text_to_read = result
                break
        if not text_to_read or not str(text_to_read).strip():
            return False
        deliver = getattr(self, "_fa_deliver_spoken_response", None)
        if deliver is None:
            return False
        await deliver(text_to_read, speakable_symbols=True, read_all=True)
        logger.info("Spoke clear read request (%s chars); skipping follow-up", len(text_to_read))
        self._spoke_clear_read_request = True
        return True

    @staticmethod
    def _is_verified_ticket_result(tool_name: str, result: str) -> bool:
        if tool_name != "create_ticket":
            return False
        text = str(result or "")
        return bool(
            re.search(r"\b(?:created|added|updated)\s+ticket\s+#?\d+\b", text, re.I)
            or re.search(r"\bticket\s+#\d+\b", text, re.I)
        ) and not text.lower().startswith(("error", "failed"))

    def _tickets_verified_since_last_user(self) -> bool:
        for message in reversed(self._messages):
            if message.get("role") == "user":
                break
            if message.get("role") == "tool" and self._is_verified_ticket_result(
                str(message.get("name") or ""), str(message.get("content") or "")
            ):
                return True
        return False

    @classmethod
    def _tool_execution_timeout_seconds(cls, func_name: str, func_args: dict) -> float:
        """Return the outer tool ceiling without defeating worker timing policy.

        Project workers already calculate a model-aware ceiling (including cold
        local-model loading).  The former blanket 90 second wrapper cancelled
        Pi before that policy could do its job.
        """
        if func_name == "message_agent":
            # Agent-to-agent chains up to a few replies; the ceiling must cover
            # the budget (AGENT_REPLY_TIMEOUT_SECS per reply) or a legitimate
            # chain is cancelled mid-flight and the tool reports a timeout.
            try:
                from distr.core.agent_groups import AGENT_REPLY_TIMEOUT_SECS

                return 3 * float(AGENT_REPLY_TIMEOUT_SECS) + 60.0
            except Exception:
                return 420.0
        if func_name in cls._LONG_RUNNING_TOOL_TIMEOUTS:
            return cls._LONG_RUNNING_TOOL_TIMEOUTS[func_name]
        if func_name != "pi_agent":
            return cls._TOOL_EXECUTION_TIMEOUT_SEC

        from distr.core.workflow.run_limits import resolve_run_limits

        fallback = float(resolve_run_limits().hard_seconds)
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.project_cli_backends.timing import (
                ollama_model_loaded,
                resolve_worker_timing,
            )

            project_name = str((func_args or {}).get("project_name") or "").strip()
            with get_session() as session:
                query = session.query(Project).filter(Project.deleted_at.is_(None))
                if project_name:
                    project = query.filter(Project.name.ilike(f"%{project_name}%")).first()
                else:
                    project = query.filter(Project.in_use.is_(True)).first()
                if project is None:
                    return fallback
                backend = str(project.coding_backend or "pi")
                model = str(project.coding_backend_model or "auto")

            loaded = None
            if backend == "pi" and model and "/" not in model:
                loaded = ollama_model_loaded(model)
            policy = resolve_worker_timing(
                backend_id=backend,
                model=model,
                complexity="medium",
                configured_timeout_seconds=600,
                model_loaded=loaded,
            )
            return float(policy.timeout_seconds)
        except Exception:
            logger.debug("Could not resolve Pi outer timeout; using fallback", exc_info=True)
            return fallback

    async def _run_tool_with_timeout(self, tool, func_args: dict, func_name: str):
        """Run a blocking tool in the executor with a hard timeout."""
        loop = asyncio.get_running_loop()
        watch = getattr(self, "_run_progress_watch", None)
        if watch is not None:
            safe_func_args = self._normalize_tool_kwargs(tool, func_args)
            return await loop.run_in_executor(None, lambda: tool._run(**safe_func_args))
        timeout_seconds = self._tool_execution_timeout_seconds(func_name, func_args)
        try:
            safe_func_args = self._normalize_tool_kwargs(tool, func_args)
            return await asyncio.wait_for(
                loop.run_in_executor(None, lambda t=tool, a=safe_func_args: t._run(**a)),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError(
                f"Tool '{func_name}' timed out after {timeout_seconds:.0f} seconds"
            ) from exc

    async def _push_pipeline_frame(self, frame):
        """Push a frame through the active pipeline direction."""
        await self.push_frame(frame, getattr(self, "_pipeline_direction", None))

    async def _generate_response(self):
        """Orchestrator: stream → tool calls → feed results back → repeat until done.

        Runs an agentic loop: the LLM can call tools, and the results are fed back
        for as many rounds as needed (like pi's agent loop). Stops when the LLM
        responds with text only (no tool calls) or hits MAX_TOOL_ROUNDS.
        """
        import time as _time

        from distr.core.project_cli_backends.progress_watch import ProgressStopped, ProgressWatch

        _t0 = _time.time()
        end_frame_sent = False
        full_content = ""
        follow_up_content = ""

        # Capture this response's token. If a newer generation starts while we
        # are still running (e.g. a barge-in during a blocking tool call), we
        # must not push another spoken response.
        my_generation = self._response_generation
        remote_request_id = (
            getattr(self, "_external_request_id", None)
            if getattr(self, "_external_surface", None) == "remote" else None
        )

        self._cancelled = False
        self._active_chat_stream_id = None
        self._chat_stream_terminal_emitted = False
        self._interruption_cleanup_key = None
        logger.info("%s: _generate_response() started (_speaker_enabled=%s)", self.SERVICE_NAME, self._speaker_enabled)

        self._propagate_telegram_flags()

        try:
            await self._refresh_system_prompt_for_generation()
            logger.info("%s: [1] refresh_system_prompt: %.3fs", self.SERVICE_NAME, _time.time() - _t0)

            # Fast action detection — bypass LLM for simple commands
            fast_action = self._check_fast_actions()
            if fast_action:
                current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                if await self._execute_fast_action(fast_action, current_chat_id):
                    return

            await self._push_pipeline_frame(LLMFullResponseStartFrame())
            current_chat_id = self._resolve_stream_chat_id()
            from distr.core.workflow.run_limits import run_limits_for_chat

            limits = await asyncio.to_thread(run_limits_for_chat, current_chat_id)
            watch = await asyncio.to_thread(ProgressWatch.for_chat, limits, current_chat_id)
            self._run_progress_watch = watch
            if self.event_queue:
                self.event_queue.put(('typing_indicator_changed', {'show': True}), block=False)
                if current_chat_id:
                    self._mark_chat_stream_started(current_chat_id)
                    self.event_queue.put(('chat_stream_started', {'chat_id': current_chat_id}), block=False)

            _t1 = _time.time()
            from distr.core.turn_runtime.waterfall import (
                TurnWaterfall,
                remember_and_compare_prefix,
            )

            waterfall = TurnWaterfall(
                chat_id=current_chat_id,
                provider=self._get_provider_name() if hasattr(self, "_get_provider_name") else self.SERVICE_NAME,
                model=str(getattr(self, "_model_name", "") or ""),
                surface=str(getattr(self, "_external_surface", None) or ("telegram" if getattr(self, "_is_telegram_request", False) else "desktop")),
            )
            waterfall.mark_submitted()
            self._active_waterfall = waterfall

            last_user_msg = ""
            for msg in reversed(self._messages):
                if msg.get('role') == 'user':
                    last_user_msg = msg.get('content', '')
                    break
            from distr.core.initiative.approval_notice import approve_all_preview, is_bulk_approval

            _t3 = _time.time()
            if is_bulk_approval(last_user_msg):
                validated_messages = self._prepare_api_messages()
                waterfall.mark_context_ready()
                full_content, tool_calls = approve_all_preview()["text"], []
                await self._push_pipeline_frame(TextFrame(text=full_content))
            else:
                tools_list = self._tools_list_for_message(last_user_msg)
                validated_messages = self._prepare_api_messages()
                waterfall.mark_context_ready()
                from distr.core.agent.services.llm.kv_prompt_compiler import compute_kv_prefix_hash

                prefix_hash = compute_kv_prefix_hash(
                    tools_list,
                    getattr(self, "_last_compiled_static_prefix", ""),
                )
                prev_hash, _ = remember_and_compare_prefix(
                    waterfall.provider, waterfall.model, current_chat_id, prefix_hash
                )
                f_cnt, h_cnt = getattr(self, "_last_frozen_tool_counts", (len(tools_list or ()), 0))
                waterfall.record_kv_prefix(
                    prefix_hash,
                    frozen_tool_count=f_cnt,
                    hinted_domain_tool_count=h_cnt,
                    previous_prefix_sha256=prev_hash,
                )
                logger.info("%s: [2] prepare_messages+tools: %.3fs (%d msgs, %d tools)",
                            self.SERVICE_NAME, _time.time() - _t1, len(validated_messages),
                            len(tools_list) if tools_list else 0)
                _t2 = _time.time()
                waterfall.mark_llm_request_sent()
                stream = self._iter_stream_with_retry(validated_messages, tools_list)
                logger.info("%s: [3] call_stream returned: %.3fs", self.SERVICE_NAME, _time.time() - _t2)
                _t3 = _time.time()
                full_content, tool_calls = await watch.wait(
                    self._consume_stream(stream, my_generation), chat_id=current_chat_id)
            if my_generation != self._response_generation or self._cancelled:
                await watch.record_stop("interrupted", current_chat_id)
                logger.info(
                    "%s: response superseded during stream — abandoning stale reply",
                    self.SERVICE_NAME,
                )
                return
            if getattr(self, '_prompt_leak_blocked', False):
                logger.warning("%s: blocked probable prompt leak from model output", self.SERVICE_NAME)
                full_content = ""
                tool_calls = []
                await self._push_pipeline_frame(LLMFullResponseEndFrame())
                end_frame_sent = True
                return
            logger.info("%s: [4] consume_stream: %.3fs (%d chars, %d tool_calls)",
                        self.SERVICE_NAME, _time.time() - _t3, len(full_content), len(tool_calls))

            # ── Guard 1: Empty round-0 response -> bounded single retry before fallback ──
            if not tool_calls and not full_content.strip() and not is_bulk_approval(last_user_msg):
                from distr.core.agent.services.llm.action_claim_guard import is_actionable_user_request

                retry_tools = tools_list if is_actionable_user_request(last_user_msg) else None
                logger.warning(
                    "%s: Empty round-0 response (0 chars, 0 tool_calls) — retrying once (tools=%s)",
                    self.SERVICE_NAME,
                    bool(retry_tools),
                )
                try:
                    retry_stream = self._iter_stream_with_retry(validated_messages, retry_tools, max_retries=2)
                    retry_content, retry_tool_calls = await watch.wait(
                        self._consume_stream(retry_stream, my_generation), chat_id=current_chat_id
                    )
                    if my_generation != self._response_generation or self._cancelled:
                        await watch.record_stop("interrupted", current_chat_id)
                        return
                    if retry_tool_calls or (retry_content and retry_content.strip()):
                        full_content, tool_calls = retry_content, retry_tool_calls
                except Exception as retry_exc:
                    logger.warning("%s: Empty-response retry failed: %s", self.SERVICE_NAME, retry_exc)

            # ── Guard 2: Zero-tool-call action hallucination -> retry with tool enforcement ──
            if not tool_calls and full_content.strip() and tools_list and not is_bulk_approval(last_user_msg):
                from distr.core.agent.services.llm.action_claim_guard import (
                    ACTION_CLAIM_CORRECTION_PROMPT,
                    UNVERIFIED_ACTION_FALLBACK,
                    detect_unverified_action_claim,
                )

                guard_available_tools = getattr(self, "_effective_tools_for_guards", None) or tools_list
                claim_reason = detect_unverified_action_claim(
                    last_user_msg, full_content, available_tools=guard_available_tools
                )
                if claim_reason:
                    logger.warning(
                        "%s: Zero-tool action claim intercepted (%s) — retrying with tool enforcement",
                        self.SERVICE_NAME,
                        claim_reason,
                    )
                    correction_messages = [
                        *validated_messages,
                        {"role": "assistant", "content": full_content},
                        {"role": "user", "content": ACTION_CLAIM_CORRECTION_PROMPT},
                    ]
                    retry_content = ""
                    retry_tool_calls = []
                    try:
                        retry_stream = self._iter_stream_with_retry(correction_messages, tools_list, max_retries=2)
                        retry_content, retry_tool_calls = await watch.wait(
                            self._consume_stream(retry_stream, my_generation), chat_id=current_chat_id
                        )
                        if my_generation != self._response_generation or self._cancelled:
                            await watch.record_stop("interrupted", current_chat_id)
                            return
                    except Exception as guard_exc:
                        logger.warning("%s: Action-claim retry failed: %s", self.SERVICE_NAME, guard_exc)

                    if retry_tool_calls:
                        full_content, tool_calls = retry_content, retry_tool_calls
                    elif retry_content.strip() and not detect_unverified_action_claim(
                        last_user_msg, retry_content, available_tools=guard_available_tools
                    ):
                        full_content = retry_content
                    else:
                        full_content = UNVERIFIED_ACTION_FALLBACK
                        if self._speaker_enabled and not getattr(self, "_is_telegram_request", False):
                            await self._push_pipeline_frame(TextFrame(text=full_content))
                        if self.event_queue:
                            self.event_queue.put(("chat_stream_token", {"token": full_content}), block=False)

            # ── Agentic tool loop: keep calling LLM while it returns tool_calls ──
            round_num = 0
            unfinished_steps_guard_retried = False
            from distr.core.agent.loop_guard import ReadLoopGuard
            max_tool_rounds = limits.tool_rounds if tool_calls else 0
            read_guard = ReadLoopGuard.for_chat()

            # If the LLM jumped straight to tool calls with no acknowledgment text,
            # speak a brief acknowledgment so the user isn't left in silence during
            # what could be a long chain. (If the LLM already wrote text before
            # the tool calls, that was already streamed in _consume_stream above.)
            from distr.core.agent.services.llm.kv_prompt_compiler import unwrap_openai_tool_calls_view

            ack_spoken = False
            if tool_calls and not full_content.strip():
                unwrapped_for_ack = unwrap_openai_tool_calls_view(tool_calls)
                if self._should_speak_acknowledgment(last_user_msg, unwrapped_for_ack):
                    from distr.core.agent.tool_audio_timing import wait_before_tool_side_effects

                    # Use 'Queued: ...' only for deferred delegations; direct inline checks
                    # say what they are checking right now instead of claiming a browser queue.
                    ack = _pre_tool_acknowledgment_text(unwrapped_for_ack)
                    ack_spoken = True
                    await self._push_pipeline_frame(TextFrame(text=ack))
                    await self._push_pipeline_frame(LLMFullResponseEndFrame())
                    await wait_before_tool_side_effects(self, ack, end_current_utterance=False)
                else:
                    self._speak_acknowledgment(last_user_msg, unwrapped_for_ack)
                    ack_spoken = True
                # The acknowledgment's EndFrame closes the TTS transport session.
                # Push a new StartFrame so follow-up text (after tool execution)
                # is recognized as a new response by the transport/pipeline.
                await self._push_pipeline_frame(LLMFullResponseStartFrame())
            elif tool_calls and full_content.strip():
                from distr.core.agent.tool_audio_timing import wait_before_tool_side_effects

                await wait_before_tool_side_effects(self, full_content.strip())

            while tool_calls and round_num < max_tool_rounds:
                round_num += 1
                logger.info("%s: Tool round %d/%d — executing %d tool call(s)",
                            self.SERVICE_NAME, round_num, max_tool_rounds, len(tool_calls))

                # Save the assistant message with tool_calls
                tool_calls = self._sanitize_tool_calls(tool_calls)
                self._messages.append({
                    "role": "assistant",
                    "content": full_content or None,
                    "tool_calls": tool_calls,
                })

                # Execute all tool calls from this round
                self._tool_execution_in_progress = True
                try:
                    if round_num == 1:
                        await watch.wait(self._execute_tool_calls_with_chaining(tool_calls), calls=tool_calls, chat_id=current_chat_id)
                    else:
                        await watch.wait(self._execute_chained_tools(tool_calls, full_content), calls=tool_calls, chat_id=current_chat_id)
                finally:
                    self._tool_execution_in_progress = False

                if my_generation != self._response_generation or self._cancelled:
                    await watch.record_stop("interrupted", current_chat_id)
                    logger.info(
                        "%s: response superseded after tool round %d — abandoning stale reply",
                        self.SERVICE_NAME, round_num,
                    )
                    return

                # request_tool can expose a cached capability during this turn.
                # Rebuild provider schemas before the follow-up so the model can
                # actually call that tool immediately instead of being told to
                # wait for another user message.
                unwrapped_round_calls = unwrap_openai_tool_calls_view(tool_calls)
                tools_list = self._tools_list_for_message(last_user_msg)
                tools_list = OpenAICompatibleLLMService._apply_read_loop_guard(
                    self, read_guard, unwrapped_round_calls, tools_list
                )
                actuator_interrupt = extract_actuator_user_interrupt(self._messages)
                if actuator_interrupt is not None:
                    # Operator pressed double-Escape to hard-stop base_jump_act: withhold all tools
                    # so no further steps or retries can run in this turn.
                    tools_list = None

                # Auto-send file to Telegram if applicable
                auto_sent = await self._auto_send_file_to_telegram()

                # After round 1: check if this is a multi-step chain that should
                # run in the background, freeing the main conversation.
                if actuator_interrupt is None and round_num == 1 and self._should_dispatch_to_background(unwrapped_round_calls):
                    # Speak a descriptive acknowledgment only if neither the LLM nor pre-round-1 already spoke one
                    if not full_content.strip() and not ack_spoken:
                        self._speak_acknowledgment(last_user_msg, unwrapped_round_calls)
                    dispatched = await self._dispatch_chain_to_background(
                        full_content, tools_list, current_chat_id, max_tool_rounds=max_tool_rounds,
                    )
                    if dispatched:
                        # Main generation is done — background chain takes over
                        end_frame_sent = True
                        tool_calls = []  # Clear so final handling knows we're done
                        break

                # Clear "read this" / "read the clipboard" requests should be spoken,
                # not sent back to the model for a clarifying question.
                if await self._speak_clear_read_request():
                    full_content = ""
                    follow_up_content = ""
                    tool_calls = []
                    end_frame_sent = True
                    break

                # Feed tool results back to the LLM for the next round
                # Pass tools so the LLM can keep calling tools if needed
                try:
                    from distr.core.chat_turns import begin_synthesis

                    begin_synthesis(current_chat_id)
                except Exception:
                    logger.debug("Could not mark chat synthesis", exc_info=True)
                guard_stream = (
                    actuator_interrupt is not None
                    or (
                        not unfinished_steps_guard_retried
                        and OpenAICompatibleLLMService._needs_unfinished_steps_continuation(self)
                    )
                )
                follow_up_content, follow_up_tool_calls = await watch.wait(
                    self._process_follow_up(tools_list=tools_list, suppress_chat_stream=guard_stream),
                    chat_id=current_chat_id,
                )
                if my_generation != self._response_generation or self._cancelled:
                    await watch.record_stop("interrupted", current_chat_id)
                    return
                if actuator_interrupt is not None:
                    follow_up_tool_calls = []
                    follow_up_content = enforce_user_interrupt_reply_truth(follow_up_content, actuator_interrupt)
                if (
                    actuator_interrupt is None
                    and not follow_up_tool_calls
                    and not unfinished_steps_guard_retried
                    and round_num < max_tool_rounds
                    and OpenAICompatibleLLMService._needs_unfinished_steps_continuation(
                        self, follow_up_content
                    )
                ):
                    unfinished_steps_guard_retried = True
                    logger.warning(
                        "%s: Model stopped after update_steps with unfinished steps and no real work executed; forcing continuation",
                        self.SERVICE_NAME,
                    )
                    if follow_up_content.strip():
                        self._messages.append({"role": "assistant", "content": follow_up_content})
                    self._messages.append({
                        "role": "user",
                        "content": OpenAICompatibleLLMService._UNFINISHED_UPDATE_STEPS_CORRECTION_PROMPT,
                    })
                    follow_up_content, follow_up_tool_calls = await watch.wait(
                        self._process_follow_up(tools_list=tools_list),
                        chat_id=current_chat_id,
                    )
                    if my_generation != self._response_generation or self._cancelled:
                        await watch.record_stop("interrupted", current_chat_id)
                        return
                elif (
                    guard_stream
                    and not follow_up_tool_calls
                    and follow_up_content.strip()
                    and self.event_queue
                ):
                    from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat

                    display = clean_model_text_for_chat(follow_up_content, strip_whitespace=False)
                    if display:
                        self.event_queue.put(('chat_stream_token', {'token': display}), block=False)
                if not follow_up_tool_calls:
                    await self._auto_send_file_to_telegram()

                # Update for next loop iteration
                full_content = follow_up_content or ""
                tool_calls = follow_up_tool_calls or []

                # If the LLM returned text but no more tool calls, we're done
                if not tool_calls and full_content.strip():
                    self._handle_follow_up_content(full_content)
                    # Follow-up already pushes Start/Text/End for TTS — do not call
                    # _send_done_after_tools() afterwards or the user hears an extra \"Done\".
                    end_frame_sent = True
                    break

                # If LLM returned neither text nor tool calls, we're done
                if not tool_calls and not full_content.strip():
                    end_frame_sent = await self._send_done_after_tools()
                    break

            # Log if we hit the limit
            if round_num >= max_tool_rounds and tool_calls:
                logger.warning("%s: Hit MAX_TOOL_ROUNDS (%d) — stopping tool loop with %d pending tool calls",
                               self.SERVICE_NAME, max_tool_rounds, len(tool_calls))
                OpenAICompatibleLLMService._notify_round_cap(self, max_tool_rounds, tool_calls, chat_id=current_chat_id, watch=watch)

            # ── Final handling (no more tool calls) ──
            if not tool_calls:
                if full_content and full_content.strip() and round_num == 0:
                    # Round 0 = LLM returned text only, no tools at all
                    self._save_assistant_message(full_content)
                elif not end_frame_sent and round_num > 0:
                    # Tool loop finished, make sure we send Done
                    end_frame_sent = await self._send_done_after_tools()
                elif not end_frame_sent:
                    end_frame_sent = await self._handle_empty_response()
                    if not full_content.strip() and getattr(self, "_last_empty_fallback", ""):
                        full_content = self._last_empty_fallback

            elif full_content and full_content.strip():
                self._save_assistant_message(full_content)

        except asyncio.CancelledError as stop:
            if "watch" in locals():
                await watch.record_stop("interrupted", current_chat_id)
            logger.warning("%s: _generate_response cancelled (%.3fs)", self.SERVICE_NAME, _time.time() - _t0)
            full_content = follow_up_content = ""
            if (
                isinstance(stop, ProgressStopped)
                and stop.report.get("run_status") in {"stale", "wedged_tool", "run_cap", "round_limit"}
                and my_generation == self._response_generation
                and not self._cancelled
            ):
                notice = "This request stopped before I could verify a result. Please try again or narrow what you want me to check."
                is_active_remote = bool(
                    remote_request_id and remote_request_id == getattr(self, "_external_request_id", None)
                )
                is_desktop_turn = not getattr(self, "_is_telegram_request", False)
                if is_active_remote or is_desktop_turn:
                    follow_up_content = notice
                    if is_active_remote:
                        self._telegram_fallback_text = follow_up_content
                    try:
                        self._save_assistant_message(follow_up_content)
                    except Exception:
                        logger.debug("Could not save progress-stopped notice", exc_info=True)
                    if self._speaker_enabled and is_desktop_turn:
                        try:
                            await self._push_pipeline_frame(TextFrame(text=follow_up_content))
                        except Exception:
                            pass
                else:
                    follow_up_content = ""
            if self.event_queue:
                self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
            return
        except Exception as e:
            if "watch" in locals():
                await watch.record_stop("crashed", current_chat_id)
            logger.error("Error in %s generation (%.3fs): %s", self.SERVICE_NAME, _time.time() - _t0, e, exc_info=True)
            await self._handle_generation_error(e)
        finally:
            wf = getattr(self, "_active_waterfall", None)
            if wf is not None:
                wf.finish()
                self._active_waterfall = None
            logger.info("%s: total generation: %.3fs", self.SERVICE_NAME, _time.time() - _t0)
            if "watch" in locals() and getattr(self, "_run_progress_watch", None) is watch:
                self._run_progress_watch = None
            if getattr(self, "_spoke_clear_read_request", False):
                self._spoke_clear_read_request = False
                self._emit_telegram_response("", "")
            else:
                self._emit_telegram_response(full_content, follow_up_content)
            needs_end_frame = self._cleanup_generation(end_frame_sent, full_content, follow_up_content)
            if needs_end_frame:
                await self._push_pipeline_frame(LLMFullResponseEndFrame())

    def _root_chat_id(self, chat_id: int) -> int:
        """Normalise to the conversation the web UI is actually subscribed to.

        Message rows carry parent_id pointing at the conversation root; the web
        page subscribes with the root id. Tagging stream events with a child row
        made the browser drop every token, while the user's own message still
        appeared (it travels on a different event).
        """
        try:
            from distr.core.db import get_session, Chat

            with get_session() as session:
                row = session.query(Chat).filter(Chat.id == chat_id).first()
                if row is not None and getattr(row, "parent_id", None):
                    return int(row.parent_id)
        except Exception:
            logger.debug("could not normalise chat id %s", chat_id, exc_info=True)
        return chat_id

    def _resolve_stream_chat_id(self) -> int | None:
        """Chat id to tag stream events with, never None when one is knowable.

        Only the *current* chat was consulted, and on dictated turns it is often
        unset. The agent then skipped ``chat_stream_started`` entirely, so the web
        UI never created a streaming bubble: no dots, no tokens, and the finished
        reply had nothing to render into.
        """
        cid = self.chat_manager.get_current_chat() if self.chat_manager else None
        if cid:
            return self._root_chat_id(int(cid))
        try:
            from distr.core.db import get_session, Settings

            with get_session() as session:
                row = session.query(Settings).first()
                if row is not None:
                    for attr in ("last_chat_id", "agent_current_chat_id"):
                        value = getattr(row, attr, None)
                        if value:
                            return int(value)
        except Exception:
            logger.debug("%s: could not resolve a fallback chat id", self.SERVICE_NAME, exc_info=True)
        return None

    async def _refresh_system_prompt_for_generation(self):
        """Rebuild the first system message with latest dropped-files context.

        Caches the built system message per chat_id for a short TTL and
        invalidates immediately when voice/prompt hot-reload bumps generation.
        """
        from distr.core.agent.services.llm.voice_turn_policy import (
            get_voice_policy_generation,
            system_prompt_cache_ttl_sec,
        )

        current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
        ttl = system_prompt_cache_ttl_sec()
        policy_gen = get_voice_policy_generation()
        cached = getattr(self, "_system_prompt_cache", None)
        if (
            ttl > 0
            and cached is not None
            and len(cached) == 4
            and cached[0] == current_chat_id
            and cached[3] == policy_gen
            and (time.monotonic() - cached[2]) < ttl
        ):
            system_msg = cached[1]
            if self._messages and self._messages[0].get('role') == 'system':
                self._messages[0] = system_msg
            else:
                self._messages.insert(0, system_msg)
            return
        try:
            system_msg = await asyncio.to_thread(
                self._build_system_message, chat_id=current_chat_id, include_tools_description=False,
            )
            self._system_prompt_cache = (current_chat_id, system_msg, time.monotonic(), policy_gen)
            if self._messages and self._messages[0].get('role') == 'system':
                self._messages[0] = system_msg
            else:
                self._messages.insert(0, system_msg)
        except Exception as e:
            logger.warning("%s: Failed to rebuild system prompt: %s", self.SERVICE_NAME, e)

    def _prepare_api_messages(self):
        """Return a validated, turn-safe request copy without mutating history."""
        from distr.core.agent.services.llm.context_selection import select_messages_for_context
        from distr.core.agent.services.llm.kv_prompt_compiler import (
            compile_openai_messages_for_kv_cache,
            is_kv_static_system_enabled,
        )
        from distr.core.agent.services.llm.voice_turn_policy import (
            voice_max_context_tokens,
            voice_prosody_instruction,
            window_messages_for_voice_turn,
        )
        from distr.core.services.context_window import context_window_for_model

        messages = list(self._messages)

        # Fast sliding window for live voice / Push-to-Talk turns.
        is_voice_turn = bool(getattr(self, "_speaker_enabled", False)) and not bool(
            getattr(self, "_is_telegram_request", False)
        )
        if is_voice_turn:
            messages = window_messages_for_voice_turn(messages)

        brevity_instruction = ""
        if is_kv_static_system_enabled():
            brevity_instruction = self._extract_brevity_instruction()
        else:
            messages = self._apply_response_style_overrides(messages)

        if is_voice_turn:
            prosody_hint = voice_prosody_instruction()
            if is_kv_static_system_enabled():
                brevity_instruction = (
                    f"{brevity_instruction}\n{prosody_hint}".strip()
                    if brevity_instruction
                    else prosody_hint
                )
            elif messages and messages[0].get("role") == "system":
                current = str(messages[0].get("content", "") or "")
                if "Voice delivery:" not in current:
                    messages[0] = {**messages[0], "content": f"{current}\n\n{prosody_hint}"}

        context_window = context_window_for_model(self._get_provider_name(), self._model_name)
        if is_voice_turn:
            context_window = min(context_window, voice_max_context_tokens())
        selected = select_messages_for_context(
            messages,
            max_tokens=context_window,
            reserve_tokens=max(2048, min(16384, context_window // 8)),
        )
        if len(selected) < len(messages):
            logger.info(
                "%s: selected %d of %d messages as complete turns for provider context",
                self.SERVICE_NAME,
                len(selected),
                len(messages),
            )
        validated = self._validate_messages(selected)
        compiled, static_prefix = compile_openai_messages_for_kv_cache(
            validated,
            domain_tool_hints=str(getattr(self, "_pending_domain_tool_hints", "") or ""),
            brevity_instruction=brevity_instruction,
        )
        self._last_compiled_static_prefix = static_prefix
        return compiled

    def _extract_brevity_instruction(self) -> str:
        """Return trailing brevity directive when requested without mutating messages[0]."""
        last_user_msg = ""
        for msg in reversed(self._messages):
            if msg.get("role") == "user":
                last_user_msg = str(msg.get("content", "") or "")
                break
        text = last_user_msg.lower()
        wants_brief = (
            "quick" in text
            or "brief" in text
            or "short" in text
            or "concise" in text
            or "just an outline" in text
            or "outline summary" in text
            or "keep it short" in text
        )
        if not wants_brief:
            return ""
        return (
            "Response style override from user instruction: be concise. "
            "Keep the reply to 3-5 bullets or <= 90 words, no preamble."
        )

    def _apply_response_style_overrides(self, messages: list) -> list:
        """Apply lightweight style constraints based on explicit user wording.

        This helps instruction fidelity for requests like "quick summary"
        without changing normal responses.
        """
        last_user_msg = ""
        for msg in reversed(self._messages):
            if msg.get("role") == "user":
                last_user_msg = str(msg.get("content", "") or "")
                break

        text = last_user_msg.lower()
        wants_brief = (
            "quick" in text
            or "brief" in text
            or "short" in text
            or "concise" in text
            or "just an outline" in text
            or "outline summary" in text
            or "keep it short" in text
        )
        if not wants_brief:
            return messages

        brevity_instruction = (
            "Response style override from user instruction: be concise. "
            "Keep the reply to 3-5 bullets or <= 90 words, no preamble."
        )
        patched = list(messages)
        if patched and patched[0].get("role") == "system":
            current = str(patched[0].get("content", "") or "")
            if brevity_instruction not in current:
                patched[0] = {**patched[0], "content": f"{current}\n\n{brevity_instruction}"}
            return patched

        patched.insert(0, {"role": "system", "content": brevity_instruction})
        return patched

    def _chat_completion_compatibility_kwargs(self, tools_list) -> dict:
        """Return provider-specific arguments for a chat completion request."""
        return {}

    async def _call_stream(self, messages, tools_list=None, max_retries=3):
        """Create a streaming chat completion with retry logic."""
        from distr.core.agent.services.llm.kv_prompt_compiler import strip_internal_system_keys

        wire_messages = strip_internal_system_keys(messages)
        retry_delay = 1.0
        last_error = None
        use_tools = tools_list

        for attempt in range(max_retries):
            try:
                return await self.client.chat.completions.create(
                    model=self._model_name,
                    messages=wire_messages,
                    tools=use_tools,
                    stream=True,
                    **self._chat_completion_compatibility_kwargs(use_tools),
                )
            except Exception as e:
                last_error = e
                err = str(e).lower()

                if use_tools and ("context_length_exceeded" in err or "context length" in err or "8192" in err):
                    logger.warning("%s: context length exceeded — retrying without tools", self.SERVICE_NAME)
                    use_tools = None
                    continue

                if attempt == 0 and use_tools and ("404" in err or "not found" in err) and "tool use" in err:
                    logger.warning("%s: Model does not support tool use, retrying without tools", self.SERVICE_NAME)
                    use_tools = None
                    continue

                if (
                    self.SERVICE_NAME == "NvidiaLLMService"
                    and use_tools
                    and "400" in err
                    and any(
                        token in err
                        for token in (
                            "unterminated string",
                            "property name enclosed in double quotes",
                            "badrequest",
                            "invalid json",
                        )
                    )
                ):
                    logger.warning(
                        "%s: malformed tool payload rejected — retrying without tools",
                        self.SERVICE_NAME,
                    )
                    use_tools = None
                    continue

                if self.SERVICE_NAME == "OpenRouterLLMService" and "no endpoints found matching your data policy" in err:
                    raise

                if (self.SERVICE_NAME == "OpenRouterLLMService" and "400" in err
                        and "developer instruction" in err and messages and messages[0].get("role") == "system"):
                    rest = messages[1:]
                    if not rest:
                        raise
                    messages = rest
                    logger.warning("%s: Model rejects system instruction, retrying without it", self.SERVICE_NAME)
                    continue

                if self._is_unresolvable_host_error(e):
                    # DNS for the provider is gone; retrying only delays failover.
                    raise

                if self._is_transient_provider_error(err):
                    if attempt < max_retries - 1:
                        logger.warning("%s: attempt %d/%d failed: %s. Retrying in %.1fs…",
                                       self.SERVICE_NAME, attempt + 1, max_retries, e, retry_delay)
                        await asyncio.sleep(retry_delay)
                        retry_delay *= 2
                        continue

                raise

        raise last_error or Exception(f"Failed to create {self.SERVICE_NAME} stream")

    @staticmethod
    def _is_unresolvable_host_error(error: BaseException) -> bool:
        """True when the provider host cannot be resolved (offline, DNS outage)."""
        import socket

        seen = 0
        current = error
        while current is not None and seen < 8:
            if isinstance(current, socket.gaierror):
                return True
            text = str(current).lower()
            if any(token in text for token in (
                "[errno 8]", "nodename nor servname", "name or service not known",
                "temporary failure in name resolution", "getaddrinfo failed",
                "no address associated with hostname",
            )):
                return True
            current = current.__cause__ or current.__context__
            seen += 1
        return False

    @staticmethod
    def _is_transient_provider_error(error: object) -> bool:
        text = str(error).lower()
        return any(token in text for token in (
            "429", "502", "503", "504", "520", "rate limit", "rate-limited",
            "connection", "timeout", "network", "overload", "temporarily unavailable",
            "service unavailable",
        ))

    async def _iter_stream_with_retry(self, messages, tools_list=None, max_retries=3):
        """Retry provider failures that happen before a stream emits any chunks."""
        delay = 1.0
        for attempt in range(max_retries):
            emitted = False
            # _call_stream already retries a failed request; repeating that
            # here multiplied the wait before failover (about 24s offline).
            stream = await self._call_stream(messages, tools_list, max_retries=max_retries)
            try:
                async for chunk in stream:
                    emitted = True
                    yield chunk
                return
            except Exception as exc:
                if (
                    emitted
                    or attempt == max_retries - 1
                    or OpenAICompatibleLLMService._is_unresolvable_host_error(exc)
                    or not self._is_transient_provider_error(exc)
                ):
                    raise
                logger.warning(
                    "%s: stream failed before first chunk: %s. Retrying in %.1fs",
                    self.SERVICE_NAME, exc, delay,
                )
                await asyncio.sleep(delay)
                delay *= 2

    async def _consume_stream(self, stream, my_generation: int = 0):
        """Consume a streaming response. Returns (full_content, tool_calls)."""
        full_content = ""
        tool_calls = []
        current_tool_call = None
        chunk_count = 0
        content_chunks = 0
        tool_call_detected = False

        wd_content_len = [0]
        wd_chunk_count = [0]
        wd_content_chunks = [0]

        generation_start = time.time()
        last_progress = [generation_start]
        self._last_tool_call_time = None
        self._prompt_leak_blocked = False
        import os as _os

        _use_clause_tts = _os.environ.get("DECISIONS_CLAUSE_STREAM_TTS", "true").strip().lower() not in {
            "0",
            "false",
            "no",
        }
        _tts_clause_chunker = None
        if _use_clause_tts and getattr(self, "_speaker_enabled", False) and not getattr(self, "_is_telegram_request", False):
            from distr.core.native_bridge import StreamingClauseChunker

            _tts_clause_chunker = StreamingClauseChunker(min_words=6, soft_words=9, max_words=18)

        async def watchdog():
            try:
                while (getattr(self, "_run_progress_watch", None) is None
                       and not self._cancelled and self._last_tool_call_time is None):
                    await asyncio.sleep(self._MAX_GENERATION_TIME_WITHOUT_TOOL)
                    idle = time.time() - last_progress[0]
                    if wd_content_chunks[0] > 0 and idle >= self._MAX_GENERATION_TIME_WITHOUT_TOOL:
                        logger.error(
                            "WATCHDOG: Forcing stop after %.1fs without stream progress (%d chunks, %d chars)",
                            idle, wd_chunk_count[0], wd_content_len[0],
                        )
                        self._cancelled = True
            except asyncio.CancelledError:
                pass

        watchdog_task = asyncio.create_task(watchdog())

        try:
            async for chunk in stream:
                if self._cancelled or my_generation != self._response_generation:
                    break
                chunk_count += 1
                wd_chunk_count[0] = chunk_count

                wf = getattr(self, "_active_waterfall", None)
                usage = getattr(chunk, "usage", None)
                if wf is not None and usage is not None:
                    try:
                        p_toks = int(getattr(usage, "prompt_tokens", 0) or 0)
                        c_toks = int(getattr(usage, "completion_tokens", 0) or 0)
                        details = getattr(usage, "prompt_tokens_details", None)
                        cached = int(getattr(details, "cached_tokens", 0) or 0) if details is not None else 0
                        uncached = max(0, p_toks - cached)
                        wf.record_provider_usage(
                            input_tokens=uncached,
                            cache_read_tokens=cached,
                            output_tokens=c_toks,
                        )
                    except Exception:
                        pass

                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if wf is not None and (getattr(delta, "content", None) or getattr(delta, "tool_calls", None)):
                    wf.mark_llm_first_token()

                if delta.content:
                    last_progress[0] = time.time()
                    full_content += delta.content
                    content_chunks += 1
                    wd_content_len[0] = len(full_content)
                    wd_content_chunks[0] = content_chunks

                    from distr.core.agent.services.llm.text_utils import looks_like_prompt_leak
                    if looks_like_prompt_leak(full_content):
                        logger.warning("%s: probable prompt leak detected at stream start; suppressing response", self.SERVICE_NAME)
                        self._prompt_leak_blocked = True
                        full_content = ""
                        tool_calls = []
                        break

                    if not tool_call_detected:
                        if '<tool_call>' in full_content or '<think>' in full_content:
                            tool_call_detected = True

                    display_chunk = delta.content
                    if not tool_call_detected:
                        from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat
                        from distr.core.agent.services.tts.prosody import strip_prosody_tags

                        display_chunk = clean_model_text_for_chat(delta.content, strip_whitespace=False)
                        if "<" in display_chunk:
                            display_chunk = strip_prosody_tags(display_chunk)

                    if self._speaker_enabled and not tool_call_detected and not getattr(self, '_is_telegram_request', False):
                        if _tts_clause_chunker is not None:
                            for spoken_clause in _tts_clause_chunker.push(delta.content):
                                await self._push_pipeline_frame(TextFrame(text=spoken_clause))
                        else:
                            from distr.core.agent.services.llm.text_utils import clean_text_for_tts
                            # Keep boundary whitespace in streamed deltas; stripping each chunk
                            # can merge words across chunks (e.g. "step " + "one" -> "stepone").
                            tts_chunk = clean_text_for_tts(
                                delta.content,
                                strip_whitespace=False,
                                preserve_prosody_tags=True,
                            )
                            if tts_chunk:
                                await self._push_pipeline_frame(TextFrame(text=tts_chunk))
                    if self.event_queue and not tool_call_detected and display_chunk:
                        self.event_queue.put(('chat_stream_token', {'token': display_chunk}), block=False)

                if delta.tool_calls:
                    tool_call_detected = True
                    self._last_tool_call_time = time.time()
                    for tc_chunk in delta.tool_calls:
                        if tc_chunk.id:
                            if current_tool_call:
                                tool_calls.append(current_tool_call)
                            current_tool_call = {
                                "id": tc_chunk.id,
                                "type": "function",
                                "function": {"name": tc_chunk.function.name, "arguments": ""},
                            }
                        elif current_tool_call and tc_chunk.function and tc_chunk.function.arguments:
                            current_tool_call["function"]["arguments"] += tc_chunk.function.arguments

            if current_tool_call:
                tool_calls.append(current_tool_call)
            if (
                _tts_clause_chunker is not None
                and not tool_call_detected
                and not getattr(self, "_prompt_leak_blocked", False)
            ):
                trailing_clause = _tts_clause_chunker.flush()
                if trailing_clause:
                    await self._push_pipeline_frame(TextFrame(text=trailing_clause))
        finally:
            if not watchdog_task.done():
                watchdog_task.cancel()
                try:
                    await watchdog_task
                except asyncio.CancelledError:
                    pass

        # INFO, not DEBUG: the chunk count is the only way to tell whether the
        # provider actually streamed. One chunk for a whole reply means the UI can
        # never show it growing, however healthy the pipeline looks.
        logger.info("%s stream: %d chunks, %d content, %d tool_calls, content_len=%d",
                    self.SERVICE_NAME, chunk_count, content_chunks, len(tool_calls), len(full_content))

        if not tool_calls and full_content and '<tool_call>' in full_content:
            parsed = self._parse_text_tool_calls(full_content)
            if parsed:
                tool_calls = parsed
                logger.info("%s: Parsed %d tool call(s) from <tool_call> text output", self.SERVICE_NAME, len(tool_calls))
            full_content = re.sub(r'<tool_call>\s*.*?\s*</tool_call>', '', full_content, flags=re.DOTALL).strip()
            full_content = re.sub(r'<tool_call>.*', '', full_content, flags=re.DOTALL).strip()

        if '<think>' in full_content:
            full_content = re.sub(r'<think>\s*.*?\s*</think>', '', full_content, flags=re.DOTALL).strip()
            full_content = re.sub(r'<think>.*', '', full_content, flags=re.DOTALL).strip()

        from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat

        return clean_model_text_for_chat(full_content), self._sanitize_tool_calls(tool_calls)

    def _parse_text_tool_calls(self, content: str) -> list:
        """Parse tool calls emitted as <tool_call>JSON</tool_call> in the text stream."""
        tool_calls = []
        pattern = re.compile(r'<tool_call>\s*(.*?)\s*</tool_call>', re.DOTALL)
        for idx, match in enumerate(pattern.finditer(content)):
            raw = match.group(1).strip()
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("Failed to parse <tool_call> JSON: %s", raw[:200])
                continue

            name = parsed.get("name")
            if not name:
                logger.warning("Skipping <tool_call> without 'name': %s", raw[:200])
                continue

            args = parsed.get("arguments") or parsed.get("parameters") or {}
            if isinstance(args, dict):
                args_str = json.dumps(args)
            elif isinstance(args, str):
                args_str = args
            else:
                args_str = json.dumps(args)

            tool_calls.append({
                "id": f"text_tc_{idx}_{int(time.time()*1000)}",
                "type": "function",
                "function": {"name": name, "arguments": args_str},
            })

        return tool_calls

    async def _execute_tool_calls_with_chaining(self, tool_calls):
        """Execute tool calls (parallelizing read-safe waves), detect ACTION REQUIRED for Telegram chaining."""
        import threading
        from distr.core.agent.services.llm.kv_prompt_compiler import (
            unwrap_domain_tool_call,
            unwrap_openai_tool_calls_view,
        )
        from distr.core.agent.services.llm.tool_concurrency import (
            ToolWaveItem,
            is_concurrent_read_safe,
            partition_into_execution_waves,
        )

        last_user_message = ""
        for msg in reversed(self._messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                last_user_message = content if isinstance(content, str) else str(content)
                break

        unwrapped_view = unwrap_openai_tool_calls_view(tool_calls)
        decisions = build_computer_use_execution_decisions(unwrapped_view)
        branch_failed = False
        tickets_verified = self._tickets_verified_since_last_user()

        prepared_items: list[ToolWaveItem] = []
        for idx, tc in enumerate(tool_calls):
            raw_name = tc["function"]["name"]
            decision = decisions[idx] if idx < len(decisions) else {"allow": True, "reason": "ok"}
            try:
                raw_args = json.loads(tc["function"]["arguments"])
            except (json.JSONDecodeError, TypeError):
                raw_args = {}
            func_name, func_args, wire_name = unwrap_domain_tool_call(raw_name, raw_args)
            func_name, func_args = self._rewrite_tool_for_intent(
                func_name, func_args, last_user_message
            )
            if last_user_message:
                func_args["last_user_message"] = last_user_message
            if getattr(self, "_is_telegram_request", False):
                func_args.setdefault("is_telegram_request", True)

            tool_obj = self._tools_dict.get(func_name)
            pre_blocked = bool(
                self._tool_intent_block_reason(
                    func_name, last_user_message, tickets_verified=tickets_verified
                )
                or tool_execution_block_reason(self, func_name, func_args, last_user_message)
                or not decision.get("allow", True)
            )
            can_parallel_read = bool(
                tool_obj is not None
                and not pre_blocked
                and is_concurrent_read_safe(func_name, func_args, tool_obj)
            )
            prepared_items.append(
                ToolWaveItem(
                    index=idx,
                    payload=(tc, wire_name, func_name, func_args, decision),
                    tool_name=func_name,
                    read_safe=can_parallel_read,
                )
            )

        wf = getattr(self, "_active_waterfall", None)
        for wave in partition_into_execution_waves(prepared_items):
            t_wave = time.perf_counter()
            if len(wave) > 1:
                chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                try:
                    from distr.core.chat_turns import apply_pending_steering_to_messages

                    apply_pending_steering_to_messages(self, chat_id)
                except Exception:
                    logger.debug("Could not apply pending chat steering", exc_info=True)

                from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                coros = []
                for item in wave:
                    tc, wire_name, func_name, func_args, _decision = item.payload
                    logger.info("Tool (parallel read): %s", func_name)
                    record_tool_start(
                        chat_id,
                        func_name,
                        metadata={"arguments": sanitized_tool_arguments(func_args)},
                    )
                    tool_obj = self._tools_dict[func_name]
                    coros.append(self._run_tool_with_timeout(tool_obj, dict(func_args), func_name))

                outcomes = await asyncio.gather(*coros, return_exceptions=True)
                for item, outcome in zip(wave, outcomes):
                    if isinstance(outcome, asyncio.CancelledError):
                        raise outcome
                    tc, wire_name, func_name, func_args, _decision = item.payload
                    if isinstance(outcome, Exception):
                        result_str = f"Error executing tool: {outcome}"
                        status = "failed"
                        branch_failed = True
                        logger.error("Error executing tool %s: %s", func_name, outcome, exc_info=True)
                    else:
                        result_str = str(outcome)
                        status = "completed"

                    record_tool_execution(
                        chat_id,
                        func_name,
                        result_str,
                        status,
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(func_args)},
                    )
                    if status == "completed":
                        remember_successful_tool_call(
                            self, func_name, func_args, last_user_message, result_str
                        )
                    if self._is_verified_ticket_result(func_name, result_str):
                        tickets_verified = True
                    if "[ACTION REQUIRED" in result_str:
                        logger.debug("Tool %s returned [ACTION REQUIRED] - will auto-chain", func_name)
                        threading.current_thread().suppress_tts_for_tool_chain = True

                    clean_content, mm_img_msg = split_multimodal_tool_result(func_name, result_str)
                    self._messages.append(
                        {
                            "tool_call_id": tc["id"],
                            "role": "tool",
                            "name": wire_name,
                            "content": clean_content,
                        }
                    )
                    if mm_img_msg is not None:
                        self._messages.append(mm_img_msg)

                if wf is not None:
                    wf.record_tool_wave(
                        [it.tool_name for it in wave],
                        parallel=True,
                        duration_ms=(time.perf_counter() - t_wave) * 1000.0,
                    )
                continue

            # Single-item wave: full sequential guards & fallbacks
            tc, wire_name, func_name, func_args, decision = wave[0].payload
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            try:
                from distr.core.chat_turns import apply_pending_steering_to_messages

                apply_pending_steering_to_messages(self, chat_id)
            except Exception:
                logger.debug("Could not apply pending chat steering", exc_info=True)

            logger.info("🔧 Tool: %s", func_name)
            resp_wire_name = wire_name if wire_name == "call_domain_tool" else func_name

            intent_block = self._tool_intent_block_reason(
                func_name,
                last_user_message,
                tickets_verified=tickets_verified,
            )
            intent_block = intent_block or tool_execution_block_reason(
                self, func_name, func_args, last_user_message
            )
            dependency_block = (
                branch_failed and func_name in self._MUTATING_ORCHESTRATION_TOOLS
            )
            if intent_block or dependency_block:
                result_str = intent_block or (
                    "Skipped dependent mutation because an earlier tool in this batch failed. "
                    "Read the failure, then retry the next mutation in a new tool round."
                )
                chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                from distr.core.agent.tool_audit import record_tool_execution
                record_tool_execution(
                    chat_id,
                    func_name,
                    result_str,
                    "failed",
                    event_queue=self.event_queue,
                    metadata={"arguments": sanitized_tool_arguments(func_args)},
                )
                self._messages.append({
                    "tool_call_id": tc["id"],
                    "role": "tool",
                    "name": resp_wire_name,
                    "content": result_str,
                })
                branch_failed = True
                if wf is not None:
                    wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                continue

            # Hard guard: prevent generic mouse fallback when a recent visual-target
            # flow already reported target-not-found / unresolved coordinates.
            if func_name == "mouse_movement":
                recent_tool_msgs = [
                    m for m in reversed(self._messages[-12:])
                    if m.get("role") == "tool"
                ]
                blocked = False
                for m in recent_tool_msgs:
                    name = str(m.get("name", ""))
                    content = str(m.get("content", ""))
                    if name == "screenshot_analyzer" and (
                        "TARGET NOT FOUND" in content
                        or "No action executed because execute_action is false." in content
                        or "[ACTION REQUIRED] Do NOT call mouse_movement" in content
                    ):
                        blocked = True
                        break
                if blocked:
                    result_str = (
                        "Blocked unsafe fallback: visual target was not resolved yet. "
                        "Do NOT use mouse_movement for this step; retry with "
                        "accessibility tree or screenshot_analyzer."
                    )
                    OpenAICompatibleLLMService._log_skipped_tool(self, chat_id, func_name, func_args, result_str, "visual_target_guard")
                    resp = {"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": result_str}
                    self._messages.append(resp)
                    if wf is not None:
                        wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                    continue

            if not decision.get("allow", True):
                result_str = (
                    "Skipped by computer-use guard: only one actioning computer-use step "
                    "is executed per round. Re-run next step after observing updated context."
                )
                OpenAICompatibleLLMService._log_skipped_tool(self, chat_id, func_name, func_args, result_str, "computer_use_guard")
                resp = {"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": result_str}
                self._messages.append(resp)
                if wf is not None:
                    wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                continue

            if func_name in self._tools_dict:
                tool = self._tools_dict[func_name]
                status = "completed"
                from distr.core.agent.tool_audit import record_tool_start

                record_tool_start(
                    chat_id,
                    func_name,
                    metadata={"arguments": sanitized_tool_arguments(func_args)},
                )
                try:
                    result = await self._run_tool_with_timeout(tool, func_args, func_name)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    result = f"Error executing tool: {e}"
                    status = "failed"
                    branch_failed = True
                    logger.error("Error executing tool %s: %s", func_name, e, exc_info=True)

                from distr.core.agent.tool_audit import record_tool_execution
                record_tool_execution(
                    chat_id,
                    func_name,
                    str(result),
                    status,
                    event_queue=self.event_queue,
                    metadata={"arguments": sanitized_tool_arguments(func_args)},
                )

                result_str = str(result)
                if status == "completed":
                    remember_successful_tool_call(
                        self, func_name, func_args, last_user_message, result_str
                    )
                if self._is_verified_ticket_result(func_name, result_str):
                    tickets_verified = True

                if "[ACTION REQUIRED" in result_str:
                    logger.debug("Tool %s returned [ACTION REQUIRED] — will auto-chain", func_name)
                    threading.current_thread().suppress_tts_for_tool_chain = True

                clean_content, mm_img_msg = split_multimodal_tool_result(func_name, result_str)
                resp = {"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": clean_content}
                self._messages.append(resp)
                if mm_img_msg is not None:
                    self._messages.append(mm_img_msg)
                if wf is not None:
                    wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                continue
            else:
                matched = self._fuzzy_match_tool(func_name) if hasattr(self, '_fuzzy_match_tool') else None
                if matched:
                    from distr.core.agent.tool_audit import record_tool_start

                    matched_args = self._normalize_tool_kwargs(matched, dict(func_args))
                    matched_block = tool_execution_block_reason(
                        self, matched.name, matched_args, last_user_message
                    )
                    if matched_block:
                        from distr.core.agent.tool_audit import record_tool_execution

                        record_tool_execution(
                            chat_id,
                            matched.name,
                            matched_block,
                            "failed",
                            event_queue=self.event_queue,
                            metadata={"arguments": sanitized_tool_arguments(matched_args)},
                        )
                        resp = {
                            "tool_call_id": tc["id"],
                            "role": "tool",
                            "name": "call_domain_tool" if wire_name == "call_domain_tool" else matched.name,
                            "content": matched_block,
                        }
                        self._messages.append(resp)
                        if wf is not None:
                            wf.record_tool_wave([matched.name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                        continue
                    record_tool_start(
                        chat_id,
                        matched.name,
                        instruction_hint=f"Matched from {func_name}",
                        metadata={"arguments": sanitized_tool_arguments(matched_args)},
                    )
                    try:
                        result = matched._run(**matched_args)
                        status = "completed"
                    except Exception as e:
                        result = f"Error: {e}"
                        status = "failed"
                    from distr.core.agent.tool_audit import record_tool_execution
                    record_tool_execution(
                        chat_id,
                        matched.name,
                        str(result),
                        status,
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(matched_args)},
                    )
                    if status == "completed":
                        remember_successful_tool_call(
                            self, matched.name, matched_args, last_user_message, result
                        )
                    resp = {
                        "tool_call_id": tc["id"],
                        "role": "tool",
                        "name": "call_domain_tool" if wire_name == "call_domain_tool" else matched.name,
                        "content": str(result),
                    }
                else:
                    OpenAICompatibleLLMService._log_skipped_tool(
                        self, chat_id, func_name, func_args, f"Tool '{func_name}' not found", "unknown_tool"
                    )
                    resp = {"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name,
                            "content": f"Error: Tool '{func_name}' not found"}

            self._messages.append(resp)
            if wf is not None:
                wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)

    def _log_skipped_tool(self, chat_id, func_name, func_args, reason: str, guard: str) -> None:
        """Every tool call the model makes lands in the event log, including skips."""
        from distr.core.agent.loop_guard import log_skipped_tool

        log_skipped_tool(chat_id, func_name, func_args, reason, guard, getattr(self, "event_queue", None))

    def _apply_read_loop_guard(self, guard, tool_calls, tools_list):
        """Nudge after many reads in a row; withhold tools so the model must answer."""
        from distr.core.agent.loop_guard import observe_tool_calls, stop_instruction

        verdict = observe_tool_calls(guard, tool_calls)
        if verdict == "nudge":
            logger.info("%s: read-loop guard nudge after %d reads", self.SERVICE_NAME, guard.consecutive_reads)
            self._messages.append({"role": "user", "content": guard.nudge_message()})
        elif verdict == "stop":
            logger.warning("%s: read-loop guard stopped tool use: %s", self.SERVICE_NAME, guard.reason)
            self._messages.append({"role": "user", "content": stop_instruction(guard)})
            self._read_loop_stopped = guard.reason
            return None
        return tools_list

    def _notify_round_cap(self, rounds: int, tool_calls, *, chat_id=None, watch=None) -> None:
        """Tell the user the tool-round cap was hit instead of only logging it."""
        from distr.core.agent.loop_guard import record_round_limit

        pending = [str((call.get("function") or {}).get("name") or "") for call in tool_calls or []]
        notice = record_round_limit(chat_id, rounds, pending, watch=watch)
        self._round_cap_notice = notice
        # A Telegram request otherwise gets no reply at all: the finally-block only sends
        # model text, and the cap fires when the model produced none.
        self._telegram_fallback_text = notice
        try:
            self._save_assistant_message(notice)
        except Exception:
            logger.debug("Could not save round-cap notice", exc_info=True)
        if getattr(self, "event_queue", None) is not None:
            try:
                self.event_queue.put(("tool_round_cap_reached", {"rounds": rounds, "pending": pending, "message": notice,
                                                               "outcome": "INCOMPLETE", "run_status": "round_limit"}), block=False)
            except Exception:
                logger.debug("Could not emit round-cap event", exc_info=True)

    async def _process_follow_up(self, tools_list=None, *, suppress_chat_stream: bool = False):
        """Make a follow-up API call after tool execution. Returns (content, tool_calls).
        
        If tools_list is provided, the LLM can call more tools in the next round.
        """

        messages = self._prepare_api_messages()
        stream = OpenAICompatibleLLMService._iter_stream_with_retry(
            self, messages, tools_list=tools_list, max_retries=3
        )
        suppress_direct_speech_completion = (
            OpenAICompatibleLLMService._last_tool_result_is_direct_speech_ack(self)
        )

        content = ""
        tool_calls = []
        current_tc = None

        async def _inner():
            nonlocal content, tool_calls, current_tc
            tool_call_detected = False
            async for chunk in stream:
                if self._cancelled:
                    break
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta

                if delta.tool_calls:
                    tool_call_detected = True
                    for tc_chunk in delta.tool_calls:
                        if tc_chunk.id:
                            if current_tc:
                                tool_calls.append(current_tc)
                            current_tc = {
                                "id": tc_chunk.id, "type": "function",
                                "function": {"name": tc_chunk.function.name, "arguments": ""},
                            }
                        elif current_tc and tc_chunk.function:
                            if tc_chunk.function.name:
                                current_tc["function"]["name"] = tc_chunk.function.name
                            if tc_chunk.function.arguments:
                                current_tc["function"]["arguments"] += tc_chunk.function.arguments

                if delta.content:
                    c = delta.content
                    content += c
                    if not tool_call_detected and '<tool_call>' in content:
                        tool_call_detected = True
                    # Do not stream follow-up content directly to TTS here.
                    # Final TTS is handled once in _handle_follow_up_content()
                    # to avoid duplicate speech for tool follow-ups.
                    if (
                        self.event_queue
                        and not tool_call_detected
                        and not suppress_direct_speech_completion
                        and not suppress_chat_stream
                    ):
                        from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat
                        display_chunk = clean_model_text_for_chat(c, strip_whitespace=False)
                        if display_chunk:
                            self.event_queue.put(('chat_stream_token', {'token': display_chunk}), block=False)

        try:
            if getattr(self, "_run_progress_watch", None) is not None:
                await _inner()
            else:
                await asyncio.wait_for(_inner(), timeout=self._FOLLOW_UP_STREAM_TIMEOUT_SEC)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning(
                "%s: Follow-up stream timed out after %.0fs",
                self.SERVICE_NAME,
                self._FOLLOW_UP_STREAM_TIMEOUT_SEC,
            )

        if current_tc:
            tool_calls.append(current_tc)

        if not tool_calls and content and '<tool_call>' in content:
            parsed = self._parse_text_tool_calls(content)
            if parsed:
                tool_calls = parsed
                content = re.sub(r'<tool_call>\s*.*?\s*</tool_call>', '', content, flags=re.DOTALL).strip()
                logger.info("%s: Parsed %d tool call(s) from follow-up <tool_call> text", self.SERVICE_NAME, len(tool_calls))

        if suppress_direct_speech_completion and not tool_calls and content:
            if OpenAICompatibleLLMService._is_generic_tool_completion(content):
                content = ""
            elif self.event_queue and not suppress_chat_stream:
                from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat
                display = clean_model_text_for_chat(content, strip_whitespace=False)
                if display:
                    self.event_queue.put(('chat_stream_token', {'token': display}), block=False)

        tool_calls = self._sanitize_tool_calls(tool_calls)
        return content, tool_calls

    async def _execute_chained_tools(self, tool_calls, follow_up_content):
        """Execute tool calls from a follow-up stream (tool chaining, with parallel read waves)."""
        import threading
        from distr.core.agent.services.llm.kv_prompt_compiler import (
            unwrap_domain_tool_call,
            unwrap_openai_tool_calls_view,
        )
        from distr.core.agent.services.llm.tool_concurrency import (
            ToolWaveItem,
            is_concurrent_read_safe,
            partition_into_execution_waves,
        )

        tool_calls = self._sanitize_tool_calls(tool_calls)
        self._messages.append({
            "role": "assistant",
            "content": follow_up_content or None,
            "tool_calls": tool_calls,
        })

        last_user_message = ""
        for msg in reversed(self._messages):
            if msg.get("role") == "user":
                last_user_message = msg.get("content", "")
                break

        unwrapped_view = unwrap_openai_tool_calls_view(tool_calls)
        decisions = build_computer_use_execution_decisions(unwrapped_view)

        prepared_items: list[ToolWaveItem] = []
        for idx, tc in enumerate(tool_calls):
            raw_name = tc["function"]["name"]
            decision = decisions[idx] if idx < len(decisions) else {"allow": True, "reason": "ok"}
            try:
                raw_args = json.loads(tc["function"]["arguments"])
            except (json.JSONDecodeError, TypeError):
                raw_args = {}

            func_name, func_args, wire_name = unwrap_domain_tool_call(raw_name, raw_args)
            func_name, func_args = self._rewrite_tool_for_intent(
                func_name, func_args, last_user_message
            )
            if last_user_message:
                func_args["last_user_message"] = last_user_message
            if getattr(self, "_is_telegram_request", False):
                func_args.setdefault("is_telegram_request", True)

            tool_obj = self._tools_dict.get(func_name)
            blocked = bool(
                tool_execution_block_reason(self, func_name, func_args, last_user_message)
                or not decision.get("allow", True)
            )
            can_parallel_read = bool(
                tool_obj is not None
                and not blocked
                and is_concurrent_read_safe(func_name, func_args, tool_obj)
            )
            prepared_items.append(
                ToolWaveItem(
                    index=idx,
                    payload=(tc, wire_name, func_name, func_args, decision),
                    tool_name=func_name,
                    read_safe=can_parallel_read,
                )
            )

        wf = getattr(self, "_active_waterfall", None)
        for wave in partition_into_execution_waves(prepared_items):
            t_wave = time.perf_counter()
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            if len(wave) > 1:
                from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                coros = []
                for item in wave:
                    tc, wire_name, func_name, func_args, _decision = item.payload
                    record_tool_start(
                        chat_id,
                        func_name,
                        metadata={"arguments": sanitized_tool_arguments(func_args)},
                    )
                    coros.append(self._run_tool_with_timeout(self._tools_dict[func_name], dict(func_args), func_name))

                outcomes = await asyncio.gather(*coros, return_exceptions=True)
                for item, outcome in zip(wave, outcomes):
                    if isinstance(outcome, asyncio.CancelledError):
                        raise outcome
                    tc, wire_name, func_name, func_args, _decision = item.payload
                    resp_wire_name = wire_name if wire_name == "call_domain_tool" else func_name
                    if isinstance(outcome, Exception):
                        logger.error("Chained tool %s failed: %s", func_name, outcome, exc_info=True)
                        error_text = f"Error: {outcome}"
                        record_tool_execution(
                            chat_id,
                            func_name,
                            error_text,
                            "failed",
                            event_queue=self.event_queue,
                        )
                        self._messages.append({"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": error_text})
                    else:
                        result_str = str(outcome)
                        record_tool_execution(
                            chat_id,
                            func_name,
                            result_str,
                            "completed",
                            event_queue=self.event_queue,
                            metadata={"arguments": sanitized_tool_arguments(func_args)},
                        )
                        remember_successful_tool_call(
                            self, func_name, func_args, last_user_message, result_str
                        )
                        if hasattr(threading.current_thread(), "suppress_tts_for_tool_chain"):
                            threading.current_thread().suppress_tts_for_tool_chain = False
                        if func_name == "send_file_to_telegram":
                            self._mark_telegram_file_sent()
                        clean_content, mm_img_msg = split_multimodal_tool_result(func_name, result_str)
                        self._messages.append({"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": clean_content})
                        if mm_img_msg is not None:
                            self._messages.append(mm_img_msg)

                if wf is not None:
                    wf.record_tool_wave(
                        [it.tool_name for it in wave],
                        parallel=True,
                        duration_ms=(time.perf_counter() - t_wave) * 1000.0,
                    )
                continue

            tc, wire_name, func_name, func_args, decision = wave[0].payload
            resp_wire_name = wire_name if wire_name == "call_domain_tool" else func_name
            block_reason = tool_execution_block_reason(
                self, func_name, func_args, last_user_message
            )
            if block_reason:
                from distr.core.agent.tool_audit import record_tool_execution

                record_tool_execution(
                    chat_id,
                    func_name,
                    block_reason,
                    "failed",
                    event_queue=self.event_queue,
                    metadata={"arguments": sanitized_tool_arguments(func_args)},
                )
                self._messages.append({
                    "tool_call_id": tc["id"],
                    "role": "tool",
                    "name": resp_wire_name,
                    "content": block_reason,
                })
                if wf is not None:
                    wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                continue

            if not decision.get("allow", True):
                self._messages.append({
                    "tool_call_id": tc["id"],
                    "role": "tool",
                    "name": resp_wire_name,
                    "content": (
                        "Skipped by computer-use guard: only one actioning computer-use step "
                        "is executed per round. Re-run next step after observing updated context."
                    ),
                })
                if wf is not None:
                    wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)
                continue

            if func_name in self._tools_dict:
                tool = self._tools_dict[func_name]
                from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                record_tool_start(
                    chat_id,
                    func_name,
                    metadata={"arguments": sanitized_tool_arguments(func_args)},
                )
                try:
                    result = await self._run_tool_with_timeout(tool, func_args, func_name)
                    result_str = str(result)
                    record_tool_execution(
                        chat_id,
                        func_name,
                        result_str,
                        "completed",
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(func_args)},
                    )
                    remember_successful_tool_call(
                        self, func_name, func_args, last_user_message, result_str
                    )

                    if hasattr(threading.current_thread(), 'suppress_tts_for_tool_chain'):
                        threading.current_thread().suppress_tts_for_tool_chain = False

                    if func_name == 'send_file_to_telegram':
                        self._mark_telegram_file_sent()

                    clean_content, mm_img_msg = split_multimodal_tool_result(func_name, result_str)
                    self._messages.append({"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": clean_content})
                    if mm_img_msg is not None:
                        self._messages.append(mm_img_msg)
                except Exception as e:
                    logger.error("Chained tool %s failed: %s", func_name, e, exc_info=True)
                    error_text = f"Error: {e}"
                    record_tool_execution(
                        chat_id,
                        func_name,
                        error_text,
                        "failed",
                        event_queue=self.event_queue,
                    )
                    self._messages.append({"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name, "content": error_text})
            else:
                self._messages.append({"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name,
                                       "content": f"Error: Tool '{func_name}' not found"})
            if wf is not None:
                wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)

    def _needs_unfinished_steps_continuation(self, reply_text: str = "") -> bool:
        """Return True when the turn updated `update_steps` with pending work but didn't act."""
        called_tools: set[str] = set()
        latest_steps_payload: dict | None = None
        for msg in reversed(getattr(self, "_messages", []) or []):
            if msg.get("role") == "user":
                break
            if msg.get("role") != "tool":
                continue
            name = str(msg.get("name") or "").strip()
            if not name:
                continue
            called_tools.add(name)
            if name == "update_steps" and latest_steps_payload is None:
                try:
                    parsed = json.loads(str(msg.get("content") or ""))
                    if isinstance(parsed, dict):
                        latest_steps_payload = parsed
                except (TypeError, json.JSONDecodeError):
                    latest_steps_payload = None
        if "update_steps" not in called_tools or (called_tools & OpenAICompatibleLLMService._ASYNC_DELEGATION_TOOLS):
            return False
        if not latest_steps_payload:
            return False
        steps = latest_steps_payload.get("steps") or []
        has_unfinished = any(
            isinstance(step, dict) and str(step.get("status") or "").lower() in {"in_progress", "pending"}
            for step in steps
        )
        if not has_unfinished:
            return False
        if called_tools.issubset(OpenAICompatibleLLMService._BOOKKEEPING_ONLY_TOOLS):
            return True
        clean_reply = str(reply_text or "").strip()
        return bool(clean_reply and OpenAICompatibleLLMService._DEFERRED_WORK_PROMISE_RE.search(clean_reply))

    @staticmethod
    def _should_speak_acknowledgment(last_user_message: str, tool_calls: list) -> bool:
        """Return True when a brief progress acknowledgment is actually useful.

        Heuristic:
        - Never speak a queued/preparing preamble for fast local tools (clipboard,
          update_steps, snippets, volume/media, UI hotkeys).
        - Strip injected RAG/clipboard/plan wrappers before counting words or
          checking long-running intent markers.
        - Use acknowledgments for likely long-running requests so users are not left
          in silence while background work begins.
        """
        if not tool_calls:
            return False

        called_names = {
            str(tc.get("function", {}).get("name", "")).strip()
            for tc in tool_calls
            if isinstance(tc, dict)
        }
        called_names.discard("")
        if called_names and called_names.issubset(OpenAICompatibleLLMService._FAST_LOCAL_NO_ACK_TOOLS):
            return False

        try:
            from distr.core.agent.services.llm.tool_execution_policy import (
                _latest_user_instruction,
            )

            cleaned_message = _latest_user_instruction(last_user_message or "")
        except Exception:
            cleaned_message = str(last_user_message or "")

        message = cleaned_message.strip().lower()
        words = [w for w in re.split(r"\s+", message) if w]

        # Short direct commands ("open chrome", "paste", "click here") should not
        # get an extra spoken preamble.
        if len(words) <= 5:
            return False

        long_running_tools = {
            "pi_agent",
            "run_workflow",
            "continue_workflow",
            "playwright_browser",
            "screenshot_analyzer",
        }
        if called_names & long_running_tools:
            return True

        long_running_intent_markers = (
            "investigate",
            "analyze",
            "debug",
            "why",
            "find out",
            "figure out",
            "look into",
            "trace",
            "diagnose",
        )
        return any(marker in message for marker in long_running_intent_markers)

    def _speak_acknowledgment(self, last_user_message: str = "", tool_calls: list | None = None):
        """Speak a brief acknowledgment when the LLM jumps straight to tool calls
        without any preceding text. Prevents the user sitting in silence during
        a long tool chain.

        The LLM may already have written acknowledgment text before the tool calls
        (which was streamed in _consume_stream). This method only fires when the
        LLM went straight to tool calls with no text at all.
        """
        import threading
        if getattr(self, '_is_telegram_request', False) or not self._speaker_enabled:
            return

        # Don't acknowledge if TTS is already suppressed (e.g. nested chain)
        if getattr(threading.current_thread(), 'suppress_tts_for_tool_chain', False):
            return

        if not self._should_speak_acknowledgment(last_user_message, tool_calls or []):
            return

        try:
            from distr.core.signals import speak_text_directly_event_queue

            speak_text_directly_event_queue(_pre_tool_acknowledgment_text(tool_calls or []))
        except Exception:
            pass

    def _should_dispatch_to_background(self, tool_calls: list) -> bool:
        """Determine if a tool chain should run in the background.

        Multi-step chains (screenshot → save → attach, etc.) should run in the
        background so the user can continue the conversation. Single fast tool
        calls stay inline.

        Triggers:
        - Any tool returned [ACTION REQUIRED] (explicit chain signal)
        - Tools known to produce multi-step chains (screenshot_analyzer with
          capture_only, pi_agent)

        NOT dispatched to background for Telegram requests (response must go
        back to the Telegram API synchronously).
        """
        # Telegram requests need synchronous response — don't dispatch
        if getattr(self, '_is_telegram_request', False):
            return False
        # Check for [ACTION REQUIRED] in tool results — definitive chain signal
        for msg in self._messages:
            if msg.get("role") == "tool":
                content = msg.get("content", "")
                if "[ACTION REQUIRED" in content:
                    return True

        # Check tool names for chain-prone tools
        from distr.core.agent.services.llm.background_chain import BackgroundChainRunner
        if BackgroundChainRunner.is_multi_tool_chain(tool_calls):
            return True

        return False

    async def _dispatch_chain_to_background(self, initial_content: str,
                                             tools_list: list,
                                             chat_id: int = None, *, max_tool_rounds: int | None = None) -> bool:
        """Dispatch the remaining tool chain to a background task.

        Takes a snapshot of current messages so the background chain works
        in isolation. The main generation returns (user can keep talking).
        When the background chain completes, it announces the result via TTS.

        Returns True if dispatch succeeded, False if it should stay inline.
        """
        from distr.core.agent.services.llm.background_chain import BackgroundChainRunner

        # Cancel any existing background chain
        if hasattr(self, '_background_chain') and self._background_chain:
            self._background_chain.cancel()

        # Take a snapshot of messages for the background chain
        messages_snapshot = list(self._messages)

        runner = BackgroundChainRunner(
            service=self,
            messages_snapshot=messages_snapshot,
            tools_list=tools_list,
            chat_id=chat_id,
            event_queue=self.event_queue,
            max_tool_rounds=max_tool_rounds,
            progress_watch=getattr(self, "_run_progress_watch", None),
        )
        self._background_chain = runner

        logger.info("%s: Dispatching tool chain to background (round 1 done inline)",
                    self.SERVICE_NAME)

        # Keep typing indicator on so the user knows work is happening
        if self.event_queue:
            self.event_queue.put(('typing_indicator_changed', {'show': True}), block=False)

        # Create the background task
        runner.task = asyncio.create_task(
            self._run_background_chain(runner, initial_content),
            name=f"{self.SERVICE_NAME}_background_chain"
        )

        return True

    async def _run_background_chain(self, runner: 'BackgroundChainRunner',
                                     initial_content: str):
        """Wrapper that runs a BackgroundChainRunner and handles completion/cleanup."""
        try:
            await runner.run(initial_content=initial_content, initial_tool_results=[])
        except asyncio.CancelledError:
            logger.info("%s: Background chain cancelled", self.SERVICE_NAME)
            if self.event_queue:
                try:
                    self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
                except Exception:
                    pass
            self._emit_chat_stream_finished("", status="cancelled")
        except Exception as e:
            logger.error("%s: Background chain error: %s", self.SERVICE_NAME, e, exc_info=True)
            err_text = "Sorry, something went wrong while finishing that task."
            chat_id = runner.chat_id or (self.chat_manager.get_current_chat() if self.chat_manager else None)
            if chat_id and self.chat_manager:
                try:
                    chat_row_id = self.chat_manager.add_assistant_message(chat_id, err_text)
                    if self.event_queue:
                        self.event_queue.put(
                            ('chat_message_added', {'chat_id': chat_id, 'role': 'assistant', 'content': err_text, 'chat_row_id': chat_row_id}),
                            block=False,
                        )
                        self.event_queue.put(('chat_updated', {'chat_id': chat_id}), block=False)
                except Exception:
                    logger.debug("Could not persist background chain error message", exc_info=True)
            if chat_id:
                try:
                    from distr.core.chat_turns import terminal_turn

                    terminal_turn(int(chat_id), "turn_failed", summary=err_text)
                except Exception:
                    logger.debug("Could not mark background chain turn_failed", exc_info=True)
            if self.event_queue:
                try:
                    self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
                except Exception:
                    pass
            self._emit_chat_stream_finished(err_text, status="failed")
            # Announce error via TTS
            if getattr(self, '_is_telegram_request', False) or not self._speaker_enabled:
                return
            try:
                from distr.core.signals import speak_text_directly_event_queue
                speak_text_directly_event_queue(err_text)
            except Exception:
                pass
        finally:
            # Clear the reference
            if hasattr(self, '_background_chain') and self._background_chain is runner:
                self._background_chain = None

    def _handle_follow_up_content(self, content):
        """Save follow-up content to history and speak it via TTS.

        Chat/history store redacted paths (see ``redact_filesystem_paths_for_conversation``).
        TTS uses ``clean_text_for_tts`` which also redacts paths. Only the explicit tool-chain
        suppress flag skips speech here.
        """
        import threading

        content = OpenAICompatibleLLMService._ground_follow_up_content(self, content)
        if not content:
            return

        should_suppress = getattr(threading.current_thread(), 'suppress_tts_for_tool_chain', False)

        from distr.core.agent.services.llm.text_utils import (
            clean_model_text_for_chat,
            clean_text_for_tts,
        )

        display = clean_model_text_for_chat(content)
        self._messages.append({"role": "assistant", "content": display})
        if self.chat_manager:
            chat = self.chat_manager.get_current_chat()
            if chat:
                self.chat_manager.add_assistant_message(chat, display)

        # For Telegram requests, store as fallback since TextFrames aren't pushed to TTS
        if getattr(self, '_is_telegram_request', False):
            self._telegram_fallback_text = display

        # Push to TTS pipeline so the user hears the follow-up response.
        # Only suppress for raw file paths — normal conversational follow-ups
        # after tool calls (e.g. "Here's the transcription summary...") should be spoken.
        if not should_suppress and self._speaker_enabled and not getattr(self, '_is_telegram_request', False):
            import asyncio
            cleaned = clean_text_for_tts(content)
            if cleaned and cleaned.strip():
                try:
                    asyncio.ensure_future(self._push_pipeline_frame(LLMFullResponseStartFrame()))
                    asyncio.ensure_future(self._push_pipeline_frame(TextFrame(text=cleaned)))
                    asyncio.ensure_future(self._push_pipeline_frame(LLMFullResponseEndFrame()))
                except Exception as e:
                    logger.debug("Could not push follow-up TTS frame: %s", e)

        if should_suppress:
            threading.current_thread().suppress_tts_for_tool_chain = False

    @classmethod
    def _is_generic_tool_completion(cls, text):
        return (text or "").strip().lower() in cls._GENERIC_TOOL_COMPLETIONS

    def _ground_follow_up_content(self, content: str) -> str:
        """Replace a bare completion claim with the latest concrete tool evidence."""
        if not OpenAICompatibleLLMService._is_generic_tool_completion(content):
            return content
        for message in reversed(getattr(self, "_messages", []) or []):
            if message.get("role") == "user":
                break
            if message.get("role") != "tool":
                continue
            result = str(message.get("content") or "").strip()
            if not result:
                continue
            lowered = result.lower()
            if lowered.startswith(("error", "failed", "blocked", "skipped")):
                return f"I couldn't complete that. {result}"
            return result
        return content

    @classmethod
    def _is_direct_speech_tool_ack(cls, tool_name, content):
        return (
            (tool_name or "").strip() in cls._DIRECT_SPEECH_TOOLS
            and cls._is_generic_tool_completion(content)
        )

    def _last_tool_result_is_direct_speech_ack(self):
        for msg in reversed(self._messages):
            if msg.get("role") == "tool":
                return OpenAICompatibleLLMService._is_direct_speech_tool_ack(
                    msg.get("name"),
                    msg.get("content"),
                )
        return False

    async def _send_done_after_tools(self):
        """Send TTS response after tool execution, using tool results when meaningful. Returns True (end_frame sent)."""
        import json as _json

        from distr.core.agent.services.llm.text_utils import (
            brief_tool_completion_message,
            humanize_tool_completion,
            humanize_silent_navigation_json,
        )

        # Check if the last tool result requested silence (e.g. legacy open_page JSON with silent)
        is_silent = False
        tool_result_text = None
        last_tool_name = ""
        action_tool_spoke_directly = False
        action_ack_prefixes = ("running action ", "action stopped", "paused", "resumed", "done")
        action_tool_names = {"play_action", "stop_action", "pause_action", "resume_action"}
        for msg in reversed(self._messages):
            if msg.get("role") == "tool":
                tool_name = (msg.get("name") or "").strip()
                last_tool_name = tool_name
                content = msg.get("content", "")
                effective = content
                if content:
                    human_nav = humanize_silent_navigation_json(content)
                    if human_nav:
                        effective = human_nav
                    else:
                        try:
                            parsed = _json.loads(content)
                            if isinstance(parsed, dict) and parsed.get("silent"):
                                is_silent = True
                        except (ValueError, TypeError):
                            pass
                # Some action tools already announce status via speak_text_directly_event_queue.
                # Suppress LLM fallback speech for those acknowledgements to avoid repeats.
                if tool_name in action_tool_names and isinstance(content, str):
                    lowered = content.strip().lower()
                    if lowered.startswith(action_ack_prefixes):
                        action_tool_spoke_directly = True
                # Collect the last meaningful tool result for TTS/history
                eff_str = str(effective).strip() if effective else ""
                if (
                    eff_str
                    and "[ACTION REQUIRED" not in eff_str
                    and not eff_str.lower().startswith("error:")
                ):
                    tool_result_text = eff_str[:2000]  # Cap at 2000 chars
                break  # Only check the most recent tool result

        generic_ack = brief_tool_completion_message(last_tool_name)
        natural_ack = humanize_tool_completion(last_tool_name, tool_result_text)

        if OpenAICompatibleLLMService._is_direct_speech_tool_ack(last_tool_name, tool_result_text):
            await self._push_pipeline_frame(LLMFullResponseStartFrame())
            await self._push_pipeline_frame(LLMFullResponseEndFrame())
            return True

        # Fast-action screenshot already saved/spoke a user-facing reply — do not
        # append a second assistant line or replay TTS from the raw tool payload.
        if last_tool_name == "screenshot_analyzer":
            for msg in reversed(self._messages):
                role = msg.get("role")
                if role == "assistant" and (msg.get("content") or "").strip():
                    await self._push_pipeline_frame(LLMFullResponseStartFrame())
                    await self._push_pipeline_frame(LLMFullResponseEndFrame())
                    return True
                if role == "tool":
                    break

        if getattr(self, '_is_telegram_request', False):
            # For Telegram, include the tool result as context
            fallback = natural_ack or tool_result_text or generic_ack
            self._telegram_fallback_text = fallback
        elif action_tool_spoke_directly:
            # Tool already spoke via speak_text_directly_event_queue -> command handler
            # and pushed its own Start/Text/End TTS frames. Do not emit extra frames
            # from the LLM fallback path, or we can suppress/close the player UI.
            fallback = natural_ack or tool_result_text or generic_ack
            if self.chat_manager:
                chat = self.chat_manager.get_current_chat()
                if chat:
                    self.chat_manager.add_assistant_message(chat, fallback)
            self._messages.append({"role": "assistant", "content": fallback})
            return True
        elif is_silent:
            # Tool asked for no voice UI — close the segment without speaking \"Done\".
            await self._push_pipeline_frame(LLMFullResponseStartFrame())
            await self._push_pipeline_frame(LLMFullResponseEndFrame())
            return True
        elif tool_result_text:
            # We have a meaningful tool result — use it as the response instead of "Done"
            # so the user actually knows what happened.
            # Truncate long results for TTS, keeping the full text for history.
            tts_text = natural_ack or tool_result_text
            if len(tts_text) > 500:
                # For very long results, speak a brief summary
                first_line = tts_text.split('\n')[0]
                if len(first_line) > 200:
                    tts_text = first_line[:200] + "..."
                else:
                    line_count = tts_text.count('\n') + 1
                    tts_text = f"{first_line} ... and {line_count - 1} more lines."
            await self._push_pipeline_frame(LLMFullResponseStartFrame())
            await self._push_pipeline_frame(TextFrame(text=tts_text))
            fallback = natural_ack or tool_result_text
        else:
            await self._push_pipeline_frame(LLMFullResponseStartFrame())
            await self._push_pipeline_frame(TextFrame(text=generic_ack))
            fallback = generic_ack

        await self._push_pipeline_frame(LLMFullResponseEndFrame())

        if self.chat_manager:
            chat = self.chat_manager.get_current_chat()
            if chat:
                self.chat_manager.add_assistant_message(chat, fallback)
        self._messages.append({"role": "assistant", "content": fallback})
        return True

    async def _handle_empty_response(self):
        """Send an honest human-readable fallback whenever the LLM returns nothing."""
        from distr.core.agent.services.llm.action_claim_guard import EMPTY_RESPONSE_FALLBACK

        fallback = EMPTY_RESPONSE_FALLBACK
        logger.warning(
            "%s: Empty response (telegram=%s) — emitting honest fallback",
            self.SERVICE_NAME,
            getattr(self, "_is_telegram_request", False),
        )
        self._last_empty_fallback = fallback
        if self.event_queue:
            self.event_queue.put(("chat_stream_token", {"token": fallback}), block=False)
        await self._push_pipeline_frame(LLMFullResponseStartFrame())
        if self._speaker_enabled and not getattr(self, "_is_telegram_request", False):
            await self._push_pipeline_frame(TextFrame(text=fallback))
        await self._push_pipeline_frame(LLMFullResponseEndFrame())

        self._save_assistant_message(fallback)
        self._telegram_fallback_text = fallback
        return True

    async def _handle_generation_error(self, e):
        """Parse and handle API errors. Send user-friendly messages."""
        await self._surface_model_error(e, operation="generate a response")

    def _cleanup_generation(self, end_frame_sent, full_content="", follow_up_content=""):
        """Cleanup telegram flags, emit typing finished. Returns True if EndFrame needed."""
        self._cleanup_telegram_flags()

        automation_run_id = getattr(self, '_automation_subagent_run_id', None)
        if automation_run_id is not None:
            try:
                from distr.core.automation_subagent import finalize_automation_subagent_from_agent
                from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat

                automation_name = getattr(self, '_automation_subagent_name', None) or 'Automation'
                result_text = clean_model_text_for_chat(follow_up_content or full_content or "")
                finalize_automation_subagent_from_agent(
                    int(automation_run_id),
                    automation_name=automation_name,
                    success=bool((result_text or '').strip()),
                    summary=(result_text or '').strip() or 'Automation finished with no reply.',
                    speech_text=(result_text or '').strip(),
                )
            except Exception as exc:
                logger.debug("Automation subagent finalize failed: %s", exc, exc_info=True)
            finally:
                self._automation_subagent_run_id = None
                self._automation_subagent_name = None

        # Don't turn off typing indicator if a background chain is still running
        bg_running = hasattr(self, '_background_chain') and self._background_chain and (
            self._background_chain.task and not self._background_chain.task.done()
        )

        if self.event_queue and not bg_running:
            self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            if chat_id:
                from distr.core.agent.services.llm.text_utils import (
                    clean_model_text_for_chat,
                )

                result_text = clean_model_text_for_chat(
                    follow_up_content or full_content or ""
                )
                if not getattr(self, "_active_chat_stream_id", None) and not getattr(
                    self, "_chat_stream_terminal_emitted", False
                ):
                    self._mark_chat_stream_started(chat_id)
                self._emit_chat_stream_finished(result_text)

        return not end_frame_sent

    def _extract_chat_completion_text(self, response, *, log_context: str = "") -> str:
        """Return assistant text from a non-streaming chat completion, or '' if missing."""
        choices = getattr(response, "choices", None) or []
        if not choices:
            if log_context:
                logger.warning(
                    "%s via %s: empty choices (model=%s)",
                    log_context,
                    self.SERVICE_NAME,
                    self._model_name,
                )
            return ""

        choice = choices[0]
        message = getattr(choice, "message", None)
        if message is None:
            if log_context:
                logger.warning(
                    "%s via %s: missing message (model=%s, finish_reason=%s)",
                    log_context,
                    self.SERVICE_NAME,
                    self._model_name,
                    getattr(choice, "finish_reason", None),
                )
            return ""

        content = getattr(message, "content", None)
        if content is not None:
            text = str(content).strip()
            if text:
                return text

        refusal = getattr(message, "refusal", None)
        if refusal:
            return str(refusal).strip()

        if log_context:
            logger.warning(
                "%s via %s: null message content (model=%s, finish_reason=%s)",
                log_context,
                self.SERVICE_NAME,
                self._model_name,
                getattr(choice, "finish_reason", None),
            )
        return ""

    async def _generate_conversation_summary(self, conversation_messages: list) -> str:
        """Generate conversation summary using the OpenAI-compatible client."""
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
        try:
            response = await self.client.chat.completions.create(
                model=self._model_name,
                messages=[{"role": "user", "content": summary_prompt}],
                max_tokens=200,
            )
            summary = self._extract_chat_completion_text(
                response, log_context="Conversation summary"
            )
            bad_words = ['tools', 'functions', 'actions', 'capabilities', 'features',
                         'f1-f12', 'function keys', 'oracle/globe', 'chatbot system']
            if summary and not any(w in summary.lower() for w in bad_words):
                return summary
        except Exception as e:
            logger.error("Error generating conversation summary via %s: %s", self.SERVICE_NAME, e, exc_info=True)

        user_messages = [m.get('content', '') for m in conversation_messages if m.get('role') == 'user']
        if user_messages:
            return f"We were talking about {user_messages[-1][:100].lower()}."
        return "We were having a conversation, but I can't provide a summary right now."

    async def _generate_welcome_summary(self, conversation_text: str, agent_name: str) -> str:
        """Generate welcome summary using the OpenAI-compatible client."""
        summary_prompt = (
            f"You are summarizing a previous conversation between you and the user.\n\n"
            f"IMPORTANT:\n"
            f"- Summarize what you and the user were TALKING ABOUT — topics, questions, stories, tasks.\n"
            f"- ALWAYS refer to the user as \"You\" (second person).\n"
            f"- ALWAYS refer to yourself as \"I\" (first person).\n\n"
            f"Conversation history:\n{conversation_text}\n\n"
            f"Provide a brief, natural summary (max 2 sentences). Just the summary:"
        )
        try:
            used_max_completion_tokens = True
            try:
                response = await self.client.chat.completions.create(
                    model=self._model_name,
                    messages=[{"role": "user", "content": summary_prompt}],
                    max_completion_tokens=200,
                )
            except Exception as e:
                if "max_completion_tokens" in str(e) or "unsupported_parameter" in str(e):
                    used_max_completion_tokens = False
                    response = await self.client.chat.completions.create(
                        model=self._model_name,
                        messages=[{"role": "user", "content": summary_prompt}],
                        max_tokens=200,
                    )
                else:
                    raise
            summary = self._extract_chat_completion_text(
                response, log_context="Welcome summary"
            )
            if not summary and used_max_completion_tokens:
                response = await self.client.chat.completions.create(
                    model=self._model_name,
                    messages=[{"role": "user", "content": summary_prompt}],
                    max_tokens=200,
                )
                summary = self._extract_chat_completion_text(response)
            return summary
        except Exception as e:
            logger.error("Error generating welcome summary via %s: %s", self.SERVICE_NAME, e, exc_info=True)
            return ""

    @staticmethod
    def _sanitize_tool_calls(tool_calls: list | None) -> list:
        """Ensure tool-call argument strings are valid JSON before API replay."""
        if not tool_calls:
            return []

        sanitized = []
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            func = tc.get("function") or {}
            name = (func.get("name") or "").strip()
            if not name:
                continue

            raw_args = func.get("arguments", "")
            if raw_args is None:
                raw_args = ""
            if isinstance(raw_args, dict):
                args_obj = raw_args
            else:
                raw_text = str(raw_args).strip()
                if not raw_text:
                    args_obj = {}
                else:
                    try:
                        args_obj = json.loads(raw_text)
                    except (json.JSONDecodeError, TypeError):
                        logger.warning(
                            "Dropping malformed tool call arguments for %s: %r",
                            name,
                            raw_text[:120],
                        )
                        args_obj = {}

            if not isinstance(args_obj, dict):
                args_obj = {}

            tc_id = tc.get("id")
            if not tc_id:
                tc_id = f"call_{int(time.time() * 1000000)}_{hash(name) % 1000000}"

            sanitized.append({
                "id": tc_id,
                "type": tc.get("type") or "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(args_obj, ensure_ascii=False),
                },
            })
        return sanitized

    def _validate_messages(self, messages: list) -> list:
        """Validate and fix message format for OpenAI-compatible APIs."""
        if not messages:
            return messages

        validated = []
        i = 0
        while i < len(messages):
            msg = messages[i]

            if msg.get('role') == 'assistant' and msg.get('tool_calls'):
                msg = {
                    **msg,
                    "tool_calls": self._sanitize_tool_calls(msg.get("tool_calls")),
                }
                tool_call_ids = {tc.get('id') for tc in msg.get('tool_calls', [])}
                i += 1

                found_ids = set()
                tool_responses = []
                while i < len(messages) and messages[i].get('role') == 'tool':
                    tc_id = messages[i].get('tool_call_id')
                    if tc_id in tool_call_ids:
                        tool_responses.append(messages[i])
                        found_ids.add(tc_id)
                    i += 1

                if tool_call_ids - found_ids:
                    validated.append({
                        "role": "assistant",
                        "content": msg.get('content') or "Tool execution was interrupted.",
                    })
                else:
                    validated.append(msg)
                    validated.extend(tool_responses)

            elif msg.get('role') == 'tool':
                prev = validated[-1] if validated else None
                if not (prev and prev.get('role') == 'assistant' and prev.get('tool_calls')):
                    import time as _time
                    tool_name = msg.get('name', 'tool')
                    tool_content = msg.get('content', '')
                    tc_id = msg.get('tool_call_id',
                                    f"call_{int(_time.time() * 1000000)}_{hash(tool_name + str(tool_content)) % 1000000}")
                    validated.append({
                        "role": "assistant", "content": None,
                        "tool_calls": [{"id": tc_id, "type": "function",
                                        "function": {"name": tool_name, "arguments": "{}"}}],
                    })
                    fixed = msg.copy()
                    fixed['tool_call_id'] = tc_id
                    validated.append(fixed)
                else:
                    validated.append(msg)
                i += 1
            else:
                validated.append(msg)
                i += 1

        return validated

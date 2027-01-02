"""
Base LLM Service

Shared logic for all LLM providers (OpenAI, Anthropic, Groq, OpenRouter, KiloCode, Google Gemini, Ollama).
Provider subclasses only need to implement client initialization and _generate_response().

BaseLLMService inherits from LLMSharedMixin which provides:
- process_frame (voice commands, dictation, fast actions, etc.)
- process_chat_input (vision, provider verification)
- send_welcome_message (with conversation summaries)
- on_chat_changed / on_chat_deleted / on_chat_cleared
- set_hands_free / set_speaker_enabled / set_agent_name / set_listening
- set_tts_service (with tool reload)
- _setup_system_prompt / _build_system_message
- _execute_fast_action (full implementation)
- _ensure_user_message_persisted (no auto-create)
- Dictation, voice commands, Telegram helpers
"""

import asyncio
import json
import logging
import inspect
from typing import Any

from distr.core.agent.libs import (
    PIPECAT_AVAILABLE, LLMService,
)
from distr.core.agent.tools import load_tools
from distr.core.agent.services.llm.computer_use_guard import build_computer_use_execution_decisions
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    sanitized_tool_arguments,
    tool_execution_block_reason,
)
from distr.core.signals import signal_manager
from .core_mixin import LLMSharedMixin

logger = logging.getLogger(__name__)


class BaseLLMService(LLMSharedMixin, LLMService):
    """
    Base class for all LLM service providers.

    Subclasses must:
    1. Set SERVICE_NAME and DEFAULT_MODEL class attributes
    2. Initialize self.client in their __init__ before calling super().__init__()
    3. Override _generate_response() with provider-specific API call logic
    """

    SERVICE_NAME = "BaseLLM"
    DEFAULT_MODEL = "unknown"

    def __init__(self, api_key: str, model_name: str = None, system_prompt: str = None,
                 event_queue=None, is_listening=True, chat_manager=None, tts_service=None,
                 agent_name: str = "Heart", command_queue=None, confirmation_results_dict=None, **kwargs):
        if not PIPECAT_AVAILABLE:
            raise ImportError(f"Pipecat is required for {self.SERVICE_NAME}")

        super().__init__(**kwargs)

        self._api_key = api_key
        self._model_name = model_name or self.DEFAULT_MODEL
        self._is_hands_free = False
        self._is_listening = is_listening
        self._ptt_active = False
        self._voice_capture_pending = False
        self._is_dictating = False
        self._one_shot_dictation_armed = False
        self._dictation_one_shot = False  # True for command-driven one-shot dictation.
        self._dictation_release_pending = False
        self._dictation_ui_stop_sent = False
        self._dictation_output_mode = "plain"
        self._dictation_ticket_rewrite = False
        self._hands_free_before_dictation = False
        self.event_queue = event_queue
        self.chat_manager = chat_manager
        self._tts_service = tts_service
        self._agent_name = agent_name
        self._speaker_enabled = True
        self.command_queue = command_queue
        self.confirmation_results_dict = confirmation_results_dict

        from pipecat.processors.frame_processor import FrameDirection
        self._pipeline_direction = FrameDirection.DOWNSTREAM

        self._load_tools(chat_manager, tts_service, model_name, event_queue, command_queue, confirmation_results_dict)

        if self.chat_manager:
            self.chat_manager.on("current_chat_changed", self.on_chat_changed)
            self.chat_manager.on("chat_deleted", self.on_chat_deleted)
            self.chat_manager.on("chat_cleared", self.on_chat_cleared)
            try:
                signal_manager.chat_cleared.connect(self.on_chat_cleared)
            except RuntimeError:
                pass  # signal_manager may be deleted in subprocess
        try:
            signal_manager.files_indexed.connect(self._on_files_indexed)
        except (RuntimeError, Exception):
            pass

        self._username = self._get_username()
        self._setup_system_prompt(system_prompt)

        self._generation_task = None
        self._cancelled = False
        self._processed_fast_actions = set()
        self._last_repeatable_fast_action = None
        self._last_repeatable_fast_action_at = 0.0
        self._generation_requested_at = 0.0
        self._background_chain = None

        # Initialize message context from the currently selected chat so the first
        # post-restart utterance has real history instead of a fresh-session view.
        if self.chat_manager:
            try:
                self.on_chat_changed(self.chat_manager.get_current_chat())
            except Exception as e:
                logger.warning("%s: Failed to initialize chat context: %s", self.SERVICE_NAME, e)

        logger.info("%s initialized with model: %s", self.SERVICE_NAME, self._model_name)

    def _load_tools(self, chat_manager, tts_service, model_name, event_queue, command_queue, confirmation_results_dict):
        """Load tools for the LLM service.

        Uses the module-level tool cache when available (populated by
        ``warm_tool_cache`` at startup) to avoid re-instantiating all tools.
        Applies model-tier filtering so micro/small models don't receive the
        full 80+ tool surface (they'd hallucinate).
        Falls back to full instantiation if the cache is empty.
        """
        try:
            from distr.core.agent.tools.loader import _tool_cache, get_warmed_tools_list
            if _tool_cache:
                # Apply model-tier filtering from ToolRetriever
                from distr.core.agent.tool_retriever import get_tool_retriever
                tier = get_tool_retriever().classify_model_tier(model_name or "")
                if tier == "micro":
                    # Micro models: only always-on core + request_tool
                    from distr.core.agent.tool_retriever import ALWAYS_ON_NAMES
                    micro_names = ALWAYS_ON_NAMES | {"request_tool"}
                    self._tools = [
                        t for t in get_warmed_tools_list()
                        if t.name in micro_names
                    ]
                    logger.info(
                        "%s: Micro-tier model %r - %d tools (always-on + request_tool)",
                        self.SERVICE_NAME, model_name, len(self._tools),
                    )
                else:
                    # Standard / small: full set - per-request _get_filtered_tools()
                    # trims further based on user_message semantics.
                    self._tools = get_warmed_tools_list()
            else:
                self._tools = load_tools(
                    chat_manager=chat_manager,
                    use_navigation_tools=True,
                    llm_service=self,
                    tts_service=tts_service,
                    llm_model=model_name,
                    event_queue=event_queue,
                    command_queue=command_queue,
                    confirmation_results_dict=confirmation_results_dict
                )
            # dict[str, BaseTool] keyed by tool.name — used by _get_filtered_tools
            # and tool execution lookups across all provider subclasses.
            self._tools_dict = {tool.name: tool for tool in self._tools}
            logger.debug("%s: Loaded %d tools", self.SERVICE_NAME, len(self._tools))
            self._build_tool_index_async()
        except Exception as e:
            logger.error("Error loading tools for %s: %s", self.SERVICE_NAME, e)
            self._tools = []
            self._tools_dict = {}

    async def _generate_response(self):
        """Generate LLM response. Override in subclass for provider-specific API calls."""
        raise NotImplementedError(f"{self.SERVICE_NAME} must implement _generate_response()")

    def _check_fast_actions(self):
        """Check if the last user message triggers a fast action (bypasses LLM).

        Returns a DetectedAction if a fast action is found, or None.
        Shared across all providers.
        """
        from distr.core.agent.services.llm.fast_action_detector import detect_fast_action, ActionType
        from distr.core.agent.services.llm.oracle_context import strip_rag_block

        if not self._messages:
            return None
        last_message = strip_rag_block(self._messages[-1].get("content", ""))
        if not isinstance(last_message, str):
            return None
        # Skip if we already processed this exact message as a fast action
        if last_message in self._processed_fast_actions:
            return None
        fast_action = detect_fast_action(last_message)
        if fast_action and fast_action.confidence >= 0.9 and fast_action.action_type not in (ActionType.CONVERSATIONAL, ActionType.UNKNOWN):
            return fast_action
        return None

    # Runtime envelope keys injected by the LLM service. They are not model args.
    INJECTED_TOOL_CONTEXT_KEYS = frozenset({
        "last_user_message",
        "is_telegram_request",
        "_turn_image_snapshot",
    })

    @staticmethod
    def _schema_fields(tool) -> dict:
        schema = getattr(tool, "args_schema", None)
        if schema is None:
            return {}
        return (
            getattr(schema, "model_fields", None)
            or getattr(schema, "__fields__", None)
            or {}
        )

    @staticmethod
    def _run_accepts_key(tool, key: str) -> bool:
        """True when ``_run`` names ``key`` or accepts ``**kwargs``."""
        try:
            params = inspect.signature(tool._run).parameters
        except (TypeError, ValueError, AttributeError):
            return True
        if key in params:
            return True
        return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())

    @staticmethod
    def _schema_forbids_extra(tool) -> bool:
        schema = getattr(tool, "args_schema", None)
        config = getattr(schema, "model_config", {}) if schema is not None else {}
        return bool(config.get("extra") == "forbid")

    @staticmethod
    def _tool_accepts_injected_context(tool, key: str) -> bool:
        """Injected context reaches a tool only when its schema or ``_run`` accepts it."""
        schema_fields = BaseLLMService._schema_fields(tool)
        if key in schema_fields:
            return True
        try:
            params = inspect.signature(tool._run).parameters
        except (TypeError, ValueError, AttributeError):
            params = {}
        if key in params:
            return True
        if BaseLLMService._schema_forbids_extra(tool):
            return False
        return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())

    @staticmethod
    def _tolerate_stray_text_arg(tool, normalized: dict, schema_fields: dict, named_params: set[str], allow_var_kwargs: bool) -> dict:
        """Map or drop a stray ``text`` argument so schema validation can succeed."""
        if "text" not in normalized:
            return normalized
        if "text" in schema_fields or "text" in named_params or allow_var_kwargs:
            return normalized
        text_value = normalized.get("text")
        missing_required = [
            name
            for name, field in schema_fields.items()
            if name not in normalized
            and getattr(field, "is_required", lambda: False)()
        ]
        if len(missing_required) == 1 and isinstance(text_value, str):
            normalized[missing_required[0]] = text_value
        normalized.pop("text", None)
        return normalized

    @staticmethod
    def _filter_args_for_tool(tool, normalized: dict) -> dict:
        """Keep schema-declared args, named ``_run`` params, and accepted injected context."""
        schema_fields = BaseLLMService._schema_fields(tool)
        try:
            params = inspect.signature(tool._run).parameters
        except (TypeError, ValueError, AttributeError):
            params = {}
        named_params = {
            name
            for name, param in params.items()
            if name != "self" and param.kind not in (
                inspect.Parameter.VAR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
        }
        allow_var_kwargs = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        filtered: dict[str, Any] = {}
        for name, value in normalized.items():
            if name in BaseLLMService.INJECTED_TOOL_CONTEXT_KEYS:
                if BaseLLMService._tool_accepts_injected_context(tool, name):
                    filtered[name] = value
                continue
            if schema_fields:
                # Model-supplied args must be declared by the schema (or a named _run param).
                if name in schema_fields or name in named_params:
                    filtered[name] = value
                continue
            if allow_var_kwargs or name in named_params:
                filtered[name] = value
        return filtered

    @staticmethod
    def _correctable_argument_error(tool, detail: str) -> str:
        tool_name = getattr(tool, "name", tool.__class__.__name__)
        schema_fields = BaseLLMService._schema_fields(tool)
        declared = ", ".join(schema_fields) if schema_fields else "the tool's documented parameters"
        cleaned = str(detail or "").replace("\n", " ").strip()
        return (
            f"Invalid arguments for tool '{tool_name}': {cleaned}. "
            f"Retry with only these parameters: {declared}."
        )

    @staticmethod
    def _normalize_tool_kwargs(tool, tool_args: dict) -> dict:
        """Normalize and validate model-supplied arguments before invoking a tool.

        Provider adapters historically called ``_run`` directly.  That bypassed
        LangChain/Pydantic validation, allowing invented enum values (for example
        ``check_inbox``) to reach a tool and later be reported as successful work.
        Keep signature compatibility here, but make this the common validation
        boundary for every provider execution path.

        Injected context kwargs (``last_user_message``, ``is_telegram_request``,
        ``_turn_image_snapshot``) are passed only when the tool schema or ``_run``
        signature accepts them. Schema-declared args are the only model arguments
        that reach ``_run`` when the tool publishes an args schema.
        """
        if not isinstance(tool_args, dict):
            return {}

        try:
            sig = inspect.signature(tool._run)
        except (TypeError, ValueError):
            return tool_args

        params = sig.parameters
        allow_var_kwargs = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        named_params = {
            name
            for name, param in params.items()
            if name != "self" and param.kind not in (
                inspect.Parameter.VAR_KEYWORD,
                inspect.Parameter.VAR_POSITIONAL,
            )
        }
        normalized = {
            name: value
            for name, value in tool_args.items()
            if allow_var_kwargs or name in params
        }

        argument_normalizer = getattr(tool, "normalize_tool_args", None)
        if callable(argument_normalizer):
            normalized = argument_normalizer(normalized)

        schema = getattr(tool, "args_schema", None)
        schema_fields = BaseLLMService._schema_fields(tool)
        normalized = BaseLLMService._tolerate_stray_text_arg(
            tool, dict(normalized), schema_fields, named_params, allow_var_kwargs
        )
        # Drop injected context the tool cannot accept before schema validation,
        # so undeclared envelope keys never become unexpected-keyword TypeErrors.
        normalized = {
            name: value
            for name, value in normalized.items()
            if name not in BaseLLMService.INJECTED_TOOL_CONTEXT_KEYS
            or BaseLLMService._tool_accepts_injected_context(tool, name)
        }

        missing = [] if allow_var_kwargs else [
            param.name
            for param in params.values()
            if param.name != "self"
            and param.kind not in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
            and param.default is inspect.Parameter.empty
            and param.name not in normalized
        ]

        # NOTE: Older tool versions hard-validated input_path/output_format on
        # ConvertDocumentTool; allow the modern fallback behavior to run instead of
        # failing before _run() can surface a user-friendly message.
        if missing and getattr(tool, "name", "") == "convert_document":
            for fallback in ("input_path", "output_format"):
                if fallback not in normalized and any(
                    p.name == fallback for p in params.values()
                ):
                    normalized[fallback] = None

            missing = [
                param.name
                for param in params.values()
                if param.name != "self"
                and param.kind not in (
                    inspect.Parameter.VAR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                and param.default is inspect.Parameter.empty
                and param.name not in normalized
            ]

        if missing:
            tool_name = getattr(tool, "name", tool.__class__.__name__)
            raise TypeError(
                BaseLLMService._correctable_argument_error(
                    tool,
                    f"{tool_name}._run() missing required argument(s): {', '.join(missing)}",
                )
            )

        if schema is not None:
            # Validate against schema-declared fields only. Injected context is not
            # part of the model-facing schema unless the tool declared it.
            schema_payload = {
                name: value
                for name, value in normalized.items()
                if not schema_fields or name in schema_fields
            }
            BaseLLMService._clamp_numeric_schema_bounds(schema, schema_payload)
            try:
                if hasattr(schema, "model_validate"):
                    schema.model_validate(schema_payload)
                else:
                    schema.parse_obj(schema_payload)
            except Exception as exc:
                detail = str(exc).replace("\n", " ").strip()
                raise TypeError(
                    BaseLLMService._correctable_argument_error(tool, detail)
                ) from exc
            # Keep clamped schema values.
            for name, value in schema_payload.items():
                if name in normalized:
                    normalized[name] = value

        return BaseLLMService._filter_args_for_tool(tool, normalized)

    @staticmethod
    def _normalize_tool_kwargs_for_execution(tool, tool_args: dict) -> tuple[dict, str]:
        """Return ``(safe_args, error_message)``. Error messages are model-correctable."""
        try:
            return BaseLLMService._normalize_tool_kwargs(tool, tool_args), ""
        except TypeError as exc:
            return {}, str(exc)

    @staticmethod
    def _clamp_numeric_schema_bounds(schema, normalized: dict) -> None:
        """Clamp out-of-range numeric LLM guesses (e.g. limit=50 when le=30) instead of failing the tool call."""
        fields = getattr(schema, "model_fields", None)
        if not isinstance(fields, dict):
            return
        for field_name, field_info in fields.items():
            if field_name not in normalized:
                continue
            val = normalized[field_name]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                continue
            metadata = getattr(field_info, "metadata", None) or ()
            clamped = val
            for meta in metadata:
                ge = getattr(meta, "ge", None)
                le = getattr(meta, "le", None)
                gt = getattr(meta, "gt", None)
                lt = getattr(meta, "lt", None)
                if ge is not None and clamped < ge:
                    clamped = ge
                if le is not None and clamped > le:
                    clamped = le
                if gt is not None and clamped <= gt:
                    clamped = gt + (1 if isinstance(val, int) else 1e-6)
                if lt is not None and clamped >= lt:
                    clamped = lt - (1 if isinstance(val, int) else 1e-6)
            if clamped != val:
                normalized[field_name] = int(clamped) if isinstance(val, int) else clamped

    async def _execute_tool_calls(self, tool_calls: list) -> list:
        """Execute tool calls and return results. Works for OpenAI-compatible format."""
        results = []
        decisions = build_computer_use_execution_decisions(tool_calls)
        for idx, tool_call in enumerate(tool_calls):
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            try:
                from distr.core.chat_turns import apply_pending_steering_to_messages

                apply_pending_steering_to_messages(self, chat_id)
            except Exception:
                logger.debug("Could not apply pending chat steering", exc_info=True)
            decision = decisions[idx] if idx < len(decisions) else {"allow": True, "reason": "ok"}
            tool_name = tool_call["function"]["name"]
            if not decision.get("allow", True):
                from distr.core.agent.loop_guard import log_skipped_tool

                log_skipped_tool(
                    chat_id, tool_name, tool_call["function"].get("arguments"),
                    "Skipped by computer-use guard", "computer_use_guard", self.event_queue,
                )
                results.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "name": tool_name,
                    "content": (
                        "Skipped by computer-use guard: only one actioning computer-use step "
                        "is executed per round. Re-run next step after observing updated context."
                    ),
                })
                continue
            try:
                tool_args = json.loads(tool_call["function"]["arguments"])
            except json.JSONDecodeError:
                logger.error("Invalid JSON in tool arguments: %s", tool_call['function']['arguments'])
                tool_args = {}
            if getattr(self, '_is_telegram_request', False):
                tool_args.setdefault("is_telegram_request", True)
            tool_args.pop("last_user_message", None)
            for msg in reversed(getattr(self, "_messages", []) or []):
                if msg.get("role") == "user":
                    content = msg.get("content", "")
                    tool_args["last_user_message"] = content if isinstance(content, str) else str(content)
                    break

            tool = self._tools_dict.get(tool_name) or next((t for t in self._tools if t.name == tool_name), None)
            if tool:
                from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                user_text = str(tool_args.get("last_user_message") or "")
                block_reason = tool_execution_block_reason(
                    self, tool_name, tool_args, user_text
                )
                if block_reason:
                    record_tool_execution(
                        chat_id,
                        tool_name,
                        block_reason,
                        "failed",
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(tool_args)},
                    )
                    results.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "name": tool_name,
                        "content": block_reason,
                    })
                    continue
                record_tool_start(
                    chat_id,
                    tool_name,
                    metadata={"arguments": sanitized_tool_arguments(tool_args)},
                )
                try:
                    # Self-reflection: check for failure loops before re-issuing
                    reflection_prompt = None
                    if hasattr(self, 'check_before_tool_call'):
                        try:
                            reflection_prompt = self.check_before_tool_call(tool_name, tool_args)
                        except RuntimeError as re:
                            # Loop-break: too many identical failures — escalate
                            logger.warning("Tool loop-break triggered: %s", re)
                            loop = asyncio.get_running_loop()
                            result = await loop.run_in_executor(
                                None, lambda t=tool, a=tool_args: {
                                    "output": f"Stopped: {re}", "passed": False
                                } if hasattr(t, '_run') else f"Stopped: {re}"
                            )
                            results.append({
                                "role": "tool",
                                "tool_call_id": tool_call["id"],
                                "name": tool_name,
                                "content": str(result)
                            })
                            from distr.core.agent.tool_audit import record_tool_execution
                            record_tool_execution(chat_id, tool_name, str(result), "failed", event_queue=self.event_queue)
                            # Record the loop-break outcome for reflection tracking
                            if hasattr(self, 'record_tool_attempt'):
                                self.record_tool_attempt(tool_name, tool_args, "failure", str(result))
                            continue

                    # Inject reflection context if the LLM should reconsider
                    if reflection_prompt and hasattr(self, '_messages') and self._messages:
                        self._messages.append({
                            "role": "system",
                            "content": reflection_prompt,
                        })

                    loop = asyncio.get_running_loop()
                    safe_tool_args, arg_error = self._normalize_tool_kwargs_for_execution(tool, tool_args)
                    if arg_error:
                        results.append({
                            "role": "tool",
                            "tool_call_id": tool_call["id"],
                            "name": tool_name,
                            "content": arg_error,
                        })
                        continue
                    result = await loop.run_in_executor(
                        None, lambda t=tool, a=safe_tool_args: t._run(**a)
                    )
                    results.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "name": tool_name,
                        "content": str(result)
                    })
                    record_tool_execution(
                        chat_id,
                        tool_name,
                        str(result),
                        "completed",
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(safe_tool_args)},
                    )
                    remember_successful_tool_call(
                        self, tool_name, safe_tool_args, user_text, result
                    )
                    # Record successful execution for self-reflection
                    if hasattr(self, 'record_tool_attempt'):
                        self.record_tool_attempt(tool_name, safe_tool_args, "success", str(result))
                except Exception as e:
                    logger.error("Error executing tool %s: %s", tool_name, e, exc_info=True)
                    err_content = f"Error: {str(e)}"
                    results.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "name": tool_name,
                        "content": err_content
                    })
                    from distr.core.agent.tool_audit import record_tool_execution
                    record_tool_execution(chat_id, tool_name, err_content, "failed", event_queue=self.event_queue)
                    # Record failed execution for self-reflection
                    if hasattr(self, 'record_tool_attempt'):
                        self.record_tool_attempt(tool_name, tool_args, "failure", err_content)
            else:
                logger.warning("Tool not found: %s", tool_name)
                results.append({
                    "role": "tool",
                    "tool_call_id": tool_call["id"],
                    "name": tool_name,
                    "content": f"Error: Tool '{tool_name}' not found"
                })
        return results

    def _save_assistant_message(self, content: str):
        """Save assistant message to history and chat manager."""
        from distr.core.agent.services.llm.text_utils import (
            normalize_user_facing_dashes,
            redact_filesystem_paths_for_conversation,
        )

        if getattr(self, "_cancelled", False) and getattr(self, "_is_telegram_request", False):
            return
        from distr.core.agent.claim_receipt_guard import rewrite_assistant_reply

        content = rewrite_assistant_reply(content or "", getattr(self, "_messages", None))
        display = normalize_user_facing_dashes(
            redact_filesystem_paths_for_conversation(content or "")
        )
        self._messages.append({"role": "assistant", "content": display})
        if self.chat_manager:
            current_chat = self.chat_manager.get_current_chat()
            if current_chat:
                self.chat_manager.add_assistant_message(current_chat, display)

    def _get_provider_name(self) -> str:
        """Return the provider name. Override in subclass."""
        return self.SERVICE_NAME.replace("LLMService", "")

    async def _surface_model_error(self, exc, operation: str = "generate a response") -> str:
        """Show model/provider failures in chat; speak a short human line only."""
        from distr.core.agent.libs import ErrorFrame, TextFrame
        from distr.core.llm_errors import format_model_error, format_model_error_for_tts
        from distr.core.agent.services.llm.text_utils import clean_text_for_tts

        # This override shadows LLMSharedMixin._surface_model_error, so provider
        # failover must be attempted here too or chat never fails over.
        notice = ""
        try:
            from distr.core.provider_alerts import notify_provider_issue

            notify_provider_issue(
                provider=self._get_provider_name(),
                error_text=str(exc),
                role="llm",
            )
        except Exception:
            pass
        try_failover = getattr(self, "_try_provider_failover", None)
        if callable(try_failover):
            handled, notice = try_failover(exc)
            if handled:
                post = getattr(self, "_post_provider_notice", None)
                if callable(post):
                    post(notice)
                if notice and getattr(self, "_speaker_enabled", False) and not getattr(self, "_is_telegram_request", False):
                    try:
                        await self.push_frame(
                            TextFrame(text=clean_text_for_tts(notice, spoken_prose=True)),
                            getattr(self, "_pipeline_direction", None),
                        )
                    except Exception:
                        pass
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
        self._save_assistant_message(msg)
        if getattr(self, "event_queue", None):
            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            self.event_queue.put(("chat_stream_error", {"error": msg, "chat_id": chat_id}), block=False)
        if getattr(self, "_is_telegram_request", False):
            self._telegram_fallback_text = msg
        return msg

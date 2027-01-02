"""
Anthropic LLM Service

Thin provider layer on top of BaseLLMService.

Only contains:
- convert_tools_to_anthropic_format (module-level helper)
- __init__ (Anthropic client setup — delegates to BaseLLMService)
- _generate_response (Anthropic streaming + tool use)
- _format_vision_message (Anthropic image format)
- _generate_welcome_summary (Anthropic-specific API call)
"""

import asyncio
import json
import logging
import os
from typing import List, Dict, Any

from distr.core.agent.libs import (
    TextFrame, LLMFullResponseStartFrame, LLMFullResponseEndFrame,
)
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    sanitized_tool_arguments,
    tool_execution_block_reason,
)
from ..base_service import BaseLLMService

logger = logging.getLogger(__name__)

try:
    from anthropic import AsyncAnthropic
    ANTHROPIC_AVAILABLE = True
except ImportError:
    AsyncAnthropic = None
    ANTHROPIC_AVAILABLE = False
    logger.warning("Anthropic library not available")



_ANTHROPIC_TOOL_SCHEMA_CACHE: Dict[tuple, Dict[str, Any]] = {}


def convert_tools_to_anthropic_format(tools: List) -> List[Dict[str, Any]]:
    """Convert LangChain tools to compact, memoized Anthropic tool format."""
    import copy
    from distr.core.agent.services.llm.tool_format import compact_json_schema

    anthropic_tools = []
    for tool in tools:
        try:
            raw_desc = tool.description or f"Tool: {tool.name}"
            clean_desc = " ".join(str(raw_desc).split())
            args_schema = getattr(tool, "args_schema", None)
            cache_key = (
                type(tool),
                str(tool.name),
                clean_desc,
                args_schema if isinstance(args_schema, type) else id(args_schema),
            )
            cached = _ANTHROPIC_TOOL_SCHEMA_CACHE.get(cache_key)
            if cached is not None:
                anthropic_tools.append(copy.deepcopy(cached))
                continue

            if args_schema:
                schema = (
                    args_schema.model_json_schema()
                    if hasattr(args_schema, 'model_json_schema')
                    else args_schema.schema()
                )
                properties = compact_json_schema(schema.get('properties', {}))
                required = list(schema.get('required', []))
            else:
                properties = {}
                required = []

            entry: Dict[str, Any] = {
                "name": tool.name,
                "description": clean_desc,
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            }
            if len(_ANTHROPIC_TOOL_SCHEMA_CACHE) < 1024:
                _ANTHROPIC_TOOL_SCHEMA_CACHE[cache_key] = entry
            anthropic_tools.append(copy.deepcopy(entry))
        except Exception as e:
            logger.warning("Error converting tool %s to Anthropic format: %s", tool.name, e)
    return anthropic_tools


class AnthropicLLMService(BaseLLMService):
    """Anthropic Claude LLM service using Pipecat.

    Inherits common init, tool loading, signal wiring, and generation state
    from BaseLLMService. Sends the shared system prompt as an Anthropic API parameter.
    """

    SERVICE_NAME = "AnthropicLLMService"
    DEFAULT_MODEL = "claude-sonnet-5-5"

    def __init__(self, api_key: str, model_name: str = "claude-sonnet-5-5",
                 system_prompt: str = None, event_queue=None, is_listening=True,
                 chat_manager=None, tts_service=None, agent_name: str = "Heart",
                 command_queue=None, confirmation_results_dict=None, **kwargs):
        if not ANTHROPIC_AVAILABLE:
            raise ImportError("anthropic library is required for AnthropicLLMService")

        # Set up the Anthropic client BEFORE calling super().__init__()
        from distr.core.turn_runtime.http_pool import build_sdk_client_with_pool

        self.client = build_sdk_client_with_pool(
            AsyncAnthropic,
            provider="anthropic",
            api_key=api_key,
        )

        super().__init__(
            api_key=api_key, model_name=model_name, system_prompt=system_prompt,
            event_queue=event_queue, is_listening=is_listening,
            chat_manager=chat_manager, tts_service=tts_service,
            agent_name=agent_name, command_queue=command_queue,
            confirmation_results_dict=confirmation_results_dict, **kwargs,
        )

    # ------------------------------------------------------------------
    #  Anthropic-specific overrides
    # ------------------------------------------------------------------

    def _format_vision_message(self, text: str, base64_image: str, mime_type: str):
        """Anthropic vision format."""
        return [
            {"type": "text", "text": text},
            {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": base64_image}},
        ]

    async def _generate_welcome_greeting(self, prompt: str) -> str:
        """Generate a unique startup greeting via Anthropic API, returning '' on any error."""
        client = getattr(self, "client", None)
        model_name = getattr(self, "_model_name", None)
        if not client or not model_name:
            return ""
        try:
            response = await client.messages.create(
                model=model_name,
                max_tokens=120,
                messages=[{"role": "user", "content": prompt}],
            )
            return response.content[0].text.strip()
        except Exception as e:
            logger.warning(
                "Dynamic welcome greeting failed via Anthropic (%s); falling back to local greeting",
                e,
            )
            return ""

    async def _generate_welcome_summary(self, conversation_text: str, agent_name: str) -> str:
        """Generate welcome summary using Anthropic API."""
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
            response = await self.client.messages.create(
                model=self._model_name,
                max_tokens=200,
                messages=[{"role": "user", "content": summary_prompt}],
            )
            return response.content[0].text.strip()
        except Exception as e:
            logger.error("Error generating welcome summary via Anthropic: %s", e, exc_info=True)
            return ""

    # ------------------------------------------------------------------
    #  _generate_response — Anthropic streaming + tool use
    # ------------------------------------------------------------------

    async def _generate_response(self):
        """Generate LLM response using Anthropic streaming API with multi-step tool chaining."""
        from distr.core.agent.tools.vision.turn_image import bind_image_tools
        bind_image_tools(self)
        import time as _time
        from distr.core.project_cli_backends.progress_watch import ProgressStopped, ProgressWatch

        _t0 = _time.time()
        full_content = ""
        final_text = ""
        remote_request_id = (
            getattr(self, "_external_request_id", None)
            if getattr(self, "_external_surface", None) == "remote" else None
        )
        remote_cancelled = False

        def owns_request():
            return not remote_request_id or (
                getattr(self, "_external_surface", None) == "remote"
                and getattr(self, "_external_request_id", None) == remote_request_id
            )

        try:
            await self.push_frame(LLMFullResponseStartFrame(), self._pipeline_direction)

            if self.event_queue:
                self.event_queue.put(('typing_indicator_changed', {'show': True}), block=False)
                current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                if current_chat_id:
                    self.event_queue.put(('chat_stream_started', {'chat_id': current_chat_id}), block=False)

            # Fast action check (uses shared base method)
            fast_action = self._check_fast_actions()
            if fast_action:
                handled = await self._execute_fast_action(fast_action, None)
                if handled:
                    await self.push_frame(LLMFullResponseEndFrame(), self._pipeline_direction)
                    if self.event_queue:
                        self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
                        cid = self.chat_manager.get_current_chat() if self.chat_manager else None
                        if cid:
                            self.event_queue.put(('chat_stream_finished', {'chat_id': cid, 'response_text': ''}), block=False)
                    return

            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
            from distr.core.turn_runtime.waterfall import (
                TurnWaterfall,
                remember_and_compare_prefix,
            )

            waterfall = TurnWaterfall(
                chat_id=chat_id,
                provider="Anthropic",
                model=str(getattr(self, "_model_name", "") or ""),
                surface=str(getattr(self, "_external_surface", None) or ("telegram" if getattr(self, "_is_telegram_request", False) else "desktop")),
            )
            waterfall.mark_submitted()
            self._active_waterfall = waterfall

            system_message = await asyncio.to_thread(self._build_system_message, chat_id=chat_id)

            # Build Anthropic messages (system is separate)
            anthropic_messages = self._build_anthropic_messages()

            # Get tools
            last_user_msg = ""
            for msg in reversed(self._messages):
                if msg.get("role") == "user":
                    c = msg.get("content", "")
                    last_user_msg = c if isinstance(c, str) else str(c)
                    break
            anthropic_tools = self._get_anthropic_tools(last_user_msg)
            waterfall.mark_context_ready()

            from distr.core.agent.loop_guard import record_round_limit
            from distr.core.workflow.run_limits import run_limits_for_chat

            limits = await asyncio.to_thread(run_limits_for_chat, chat_id)
            watch = await asyncio.to_thread(ProgressWatch.for_chat, limits, chat_id)
            max_tool_rounds = limits.tool_rounds
            tools_executed = False
            action_claim_retried = False
            for round_num in range(max_tool_rounds + 1):
                if self._cancelled:
                    break

                cache_ttl = (os.environ.get("DECISIONSAI_ANTHROPIC_CACHE_TTL") or "1h").strip()
                cache_control: dict[str, Any] = {"type": "ephemeral"}
                if cache_ttl in {"5m", "1h"}:
                    cache_control["ttl"] = cache_ttl

                from datetime import datetime
                from distr.core.agent.services.llm.kv_prompt_compiler import (
                    build_live_time_context,
                    compile_anthropic_turn_for_kv_cache,
                    compute_kv_prefix_hash,
                )
                from distr.core.agent.services.llm.voice_turn_policy import (
                    voice_prosody_instruction,
                )

                is_voice_turn = bool(getattr(self, "_speaker_enabled", False)) and not bool(
                    getattr(self, "_is_telegram_request", False)
                )
                prosody_hint = voice_prosody_instruction() if is_voice_turn else ""

                now_local = datetime.now().astimezone()
                prev_turn_at = getattr(self, "_last_turn_clock_at", None)
                if round_num == 0:
                    self._last_turn_clock_at = now_local
                cached_system, compiled_messages, cached_tools, static_prefix = compile_anthropic_turn_for_kv_cache(
                    system_message,
                    anthropic_messages,
                    anthropic_tools,
                    domain_tool_hints=str(getattr(self, "_pending_domain_tool_hints", "") or ""),
                    brevity_instruction=prosody_hint,
                    time_context=build_live_time_context(now=now_local, last_turn_at=prev_turn_at),
                    cache_control=cache_control,
                    inject_turn_context=True,
                )
                if round_num == 0:
                    prefix_hash = compute_kv_prefix_hash(cached_tools, static_prefix)
                    prev_hash, _ = remember_and_compare_prefix(
                        "Anthropic", self._model_name, chat_id, prefix_hash
                    )
                    f_cnt, h_cnt = getattr(
                        self, "_last_frozen_tool_counts", (len(cached_tools or ()), 0)
                    )
                    waterfall.record_kv_prefix(
                        prefix_hash,
                        frozen_tool_count=f_cnt,
                        hinted_domain_tool_count=h_cnt,
                        previous_prefix_sha256=prev_hash,
                    )

                create_kwargs = dict(
                    model=self._model_name, max_tokens=4096,
                    system=cached_system, messages=compiled_messages,
                    stream=True,
                )
                if cached_tools:
                    create_kwargs["tools"] = cached_tools

                logger.info("Anthropic round %d: %d messages, tools=%s",
                            round_num, len(compiled_messages), bool(cached_tools))

                try:
                    waterfall.mark_llm_request_sent()
                    stream = await watch.wait(self.client.messages.create(**create_kwargs), chat_id=chat_id)
                except (asyncio.TimeoutError, TimeoutError):
                    await watch.record_stop("timeout", chat_id)
                    final_text = "That request timed out before finishing. Please try again or narrow what you want me to check."
                    logger.warning("Anthropic API timed out (round %d)", round_num)
                    break
                except Exception as e:
                    logger.error("Anthropic API call failed (round %d): %s", round_num, e, exc_info=True)
                    raise

                # Stream the response
                round_text = ""
                tool_use_blocks = []
                current_tool_use = None
                tool_use_detected = False

                async for event in watch.stream(stream, chat_id=chat_id):
                    if self._cancelled:
                        break

                    if event.type == "message_start":
                        msg_obj = getattr(event, "message", None)
                        usage = getattr(msg_obj, "usage", None)
                        if usage is not None:
                            waterfall.record_provider_usage(
                                input_tokens=int(getattr(usage, "input_tokens", 0) or 0),
                                cache_read_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
                                cache_creation_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
                                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                            )

                    elif event.type == "message_delta":
                        usage = getattr(event, "usage", None)
                        if usage is not None:
                            waterfall.record_provider_usage(
                                output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
                            )

                    elif event.type == "content_block_start":
                        if event.content_block.type == "tool_use":
                            waterfall.mark_llm_first_token()
                            tool_use_detected = True
                            current_tool_use = {
                                "id": event.content_block.id,
                                "name": event.content_block.name,
                                "input_json": "",
                            }
                            tool_use_blocks.append(current_tool_use)

                    elif event.type == "content_block_delta":
                        delta = event.delta
                        if delta.type == "text_delta":
                            waterfall.mark_llm_first_token()
                            round_text += delta.text
                            from distr.core.agent.services.llm.text_utils import normalize_stream_token_dashes
                            from distr.core.agent.services.tts.prosody import strip_prosody_tags
                            clean_delta = normalize_stream_token_dashes(delta.text)
                            display_delta = strip_prosody_tags(clean_delta) if "<" in clean_delta else clean_delta
                            # Only push to TTS if no tool use detected (don't read "I'll search for that")
                            if self._speaker_enabled and not tool_use_detected and not getattr(self, '_is_telegram_request', False):
                                await self.push_frame(TextFrame(text=clean_delta), self._pipeline_direction)
                            if self.event_queue and display_delta:
                                self.event_queue.put(('chat_stream_token', {'token': display_delta}), block=False)
                        elif delta.type == "input_json_delta" and current_tool_use:
                            current_tool_use["input_json"] += delta.partial_json

                    elif event.type == "content_block_stop":
                        current_tool_use = None

                if self._cancelled:
                    break
                full_content += round_text

                # No tool calls — verify no zero-tool action hallucination before finishing
                if not tool_use_blocks:
                    if not tools_executed and full_content.strip() and anthropic_tools:
                        from distr.core.agent.services.llm.action_claim_guard import (
                            ACTION_CLAIM_CORRECTION_PROMPT,
                            UNVERIFIED_ACTION_FALLBACK,
                            detect_unverified_action_claim,
                        )

                        last_user_text = self._last_user_message_text()
                        guard_tools = getattr(self, "_effective_tools_for_guards", None) or anthropic_tools
                        if detect_unverified_action_claim(
                            last_user_text, full_content, available_tools=guard_tools
                        ):
                            if not action_claim_retried and round_num < max_tool_rounds:
                                action_claim_retried = True
                                logger.warning("Anthropic: Zero-tool action claim intercepted — retrying with tool enforcement")
                                anthropic_messages.append({"role": "assistant", "content": full_content})
                                anthropic_messages.append({"role": "user", "content": ACTION_CLAIM_CORRECTION_PROMPT})
                                full_content = ""
                                continue
                            logger.warning("Anthropic: Zero-tool action claim persisted after retry — substituting honest fallback")
                            full_content = UNVERIFIED_ACTION_FALLBACK
                            if self._speaker_enabled and not getattr(self, '_is_telegram_request', False):
                                await self.push_frame(TextFrame(text=full_content), self._pipeline_direction)
                            if self.event_queue:
                                self.event_queue.put(('chat_stream_token', {'token': full_content}), block=False)
                    final_text = full_content
                    break

                if round_num >= max_tool_rounds:
                    final_text = await asyncio.to_thread(record_round_limit, chat_id, max_tool_rounds,
                                                        [tool["name"] for tool in tool_use_blocks], watch=watch)
                    if self.event_queue:
                        self.event_queue.put(("chat_stream_token", {"token": final_text}), block=False)
                    if self._speaker_enabled and not getattr(self, "_is_telegram_request", False):
                        await self.push_frame(TextFrame(text=final_text), self._pipeline_direction)
                    break

                # --- Execute tool calls ---
                tools_executed = True
                for tu in tool_use_blocks:
                    try:
                        tu["input"] = json.loads(tu.get("input_json", "{}"))
                    except json.JSONDecodeError:
                        tu["input"] = {}

                # Build assistant message with tool_use blocks
                assistant_content = []
                if round_text:
                    assistant_content.append({"type": "text", "text": round_text})
                for tu in tool_use_blocks:
                    assistant_content.append({
                        "type": "tool_use", "id": tu["id"],
                        "name": tu["name"], "input": tu["input"],
                    })
                anthropic_messages.append({"role": "assistant", "content": assistant_content})

                # Execute tools (parallelizing consecutive read-safe waves)
                from distr.core.agent.services.llm.kv_prompt_compiler import unwrap_domain_tool_call
                from distr.core.agent.services.llm.tool_concurrency import (
                    ToolWaveItem,
                    is_concurrent_read_safe,
                    partition_into_execution_waves,
                )

                watch.rounds = round_num
                tool_results = []
                user_text = (
                    self._last_user_message_text()
                    if hasattr(self, "_last_user_message_text")
                    else last_user_msg
                )
                norm_fn = getattr(self, "_normalize_tool_kwargs_for_execution", None)
                prepared_items: list[ToolWaveItem] = []
                for idx, tu in enumerate(tool_use_blocks):
                    eff_name, eff_input, _wire = unwrap_domain_tool_call(tu["name"], tu["input"])
                    t_obj = self._tools_dict.get(eff_name)
                    arg_error = ""
                    if t_obj is not None and callable(norm_fn):
                        safe_in, arg_error = norm_fn(t_obj, eff_input)
                    else:
                        fallback = getattr(self, "_normalize_tool_kwargs", None)
                        safe_in = (
                            fallback(t_obj, eff_input)
                            if (t_obj is not None and callable(fallback))
                            else eff_input
                        )
                    blocked = bool(
                        t_obj is None
                        or arg_error
                        or tool_execution_block_reason(self, eff_name, safe_in, user_text)
                    )
                    if arg_error:
                        safe_in = {"_arg_error": arg_error}
                    can_parallel = bool(
                        t_obj is not None
                        and not blocked
                        and is_concurrent_read_safe(eff_name, safe_in, t_obj)
                    )
                    prepared_items.append(
                        ToolWaveItem(
                            index=idx,
                            payload=(tu, eff_name, safe_in),
                            tool_name=eff_name,
                            read_safe=can_parallel,
                        )
                    )

                for wave in partition_into_execution_waves(prepared_items):
                    t_wave = _time.perf_counter()
                    chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                    from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                    if len(wave) > 1:
                        loop = asyncio.get_running_loop()
                        coros = []
                        for item in wave:
                            tu, eff_name, safe_in = item.payload
                            tool = self._tools_dict[eff_name]
                            logger.info("Anthropic tool (parallel read): %s (round %d)", eff_name, round_num)
                            record_tool_start(
                                chat_id,
                                eff_name,
                                metadata={"arguments": sanitized_tool_arguments(safe_in)},
                            )
                            from distr.core.agent.tool_timeout import timeout_seconds_for_tool

                            timeout_seconds = timeout_seconds_for_tool(self, eff_name, safe_in)
                            coros.append(
                                asyncio.wait_for(
                                    watch.wait(
                                        loop.run_in_executor(None, lambda t=tool, inp=dict(safe_in): t._run(**inp)),
                                        calls=[{"name": eff_name, "input": safe_in}],
                                        chat_id=chat_id,
                                    ),
                                    timeout=timeout_seconds,
                                )
                            )
                        outcomes = await asyncio.gather(*coros, return_exceptions=True)
                        for item, outcome in zip(wave, outcomes):
                            if isinstance(outcome, asyncio.CancelledError):
                                raise outcome
                            tu, eff_name, safe_in = item.payload
                            if isinstance(outcome, Exception):
                                err_content = f"Error: {outcome}"
                                tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": err_content})
                                record_tool_execution(chat_id, eff_name, err_content, "failed", event_queue=self.event_queue)
                            else:
                                res_str = str(outcome)
                                tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": res_str})
                                record_tool_execution(
                                    chat_id,
                                    eff_name,
                                    res_str,
                                    "completed",
                                    event_queue=self.event_queue,
                                    metadata={"arguments": sanitized_tool_arguments(safe_in)},
                                )
                                remember_successful_tool_call(self, eff_name, safe_in, user_text, outcome)
                        watch.rounds = round_num + 1
                        waterfall.record_tool_wave(
                            [it.tool_name for it in wave],
                            parallel=True,
                            duration_ms=(_time.perf_counter() - t_wave) * 1000.0,
                        )
                        continue

                    tu, eff_name, safe_input = wave[0].payload
                    tool = self._tools_dict.get(eff_name)
                    arg_error = ""
                    if isinstance(safe_input, dict):
                        arg_error = str(safe_input.pop("_arg_error", "") or "")
                    if arg_error:
                        record_tool_execution(
                            chat_id,
                            eff_name,
                            arg_error,
                            "failed",
                            event_queue=self.event_queue,
                        )
                        tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": arg_error})
                        waterfall.record_tool_wave([eff_name], parallel=False, duration_ms=(_time.perf_counter() - t_wave) * 1000.0)
                        continue
                    if tool:
                        try:
                            logger.info("🔧 Anthropic tool: %s (round %d)", eff_name, round_num)
                            block_reason = tool_execution_block_reason(
                                self, eff_name, safe_input, user_text
                            )
                            if block_reason:
                                record_tool_execution(
                                    chat_id,
                                    eff_name,
                                    block_reason,
                                    "failed",
                                    event_queue=self.event_queue,
                                    metadata={"arguments": sanitized_tool_arguments(safe_input)},
                                )
                                tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": block_reason})
                                waterfall.record_tool_wave([eff_name], parallel=False, duration_ms=(_time.perf_counter() - t_wave) * 1000.0)
                                continue
                            record_tool_start(
                                chat_id,
                                eff_name,
                                metadata={"arguments": sanitized_tool_arguments(safe_input)},
                            )
                            loop = asyncio.get_running_loop()
                            watch.rounds = round_num
                            from distr.core.agent.tool_timeout import timeout_seconds_for_tool

                            timeout_seconds = timeout_seconds_for_tool(self, eff_name, safe_input)
                            result = await asyncio.wait_for(
                                watch.wait(loop.run_in_executor(
                                    None, lambda t=tool, inp=safe_input: t._run(**inp)
                                ), calls=[{"name": eff_name, "input": safe_input}], chat_id=chat_id),
                                timeout=timeout_seconds,
                            )
                            tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": str(result)})
                            record_tool_execution(
                                chat_id,
                                eff_name,
                                str(result),
                                "completed",
                                event_queue=self.event_queue,
                                metadata={"arguments": sanitized_tool_arguments(safe_input)},
                            )
                            watch.rounds = round_num + 1
                            remember_successful_tool_call(
                                self, eff_name, safe_input, user_text, result
                            )
                        except Exception as e:
                            err_content = f"Error: {e}"
                            tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": err_content})
                            record_tool_execution(chat_id, eff_name, err_content, "failed", event_queue=self.event_queue)
                    else:
                        tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": f"Tool '{eff_name}' not found"})
                    waterfall.record_tool_wave([eff_name], parallel=False, duration_ms=(_time.perf_counter() - t_wave) * 1000.0)

                # Add tool results as user message and loop
                anthropic_messages.append({"role": "user", "content": tool_results})
                # Reset for next round
                full_content = ""

            if self._cancelled:
                await watch.record_stop("interrupted", chat_id)

            # --- Save final response ---
            if final_text:
                from distr.core.agent.claim_receipt_guard import (
                    rewrite_assistant_reply,
                    rewrite_premature_promise,
                )
                from distr.core.agent.services.tts.prosody import strip_prosody_tags
                from distr.core.agent.tool_outcome import outcomes_from_messages

                final_text = rewrite_assistant_reply(final_text, getattr(self, "_messages", None))
                final_text = rewrite_premature_promise(
                    final_text, outcomes_from_messages(getattr(self, "_messages", None))
                )
                persisted_text = strip_prosody_tags(final_text) if "<" in final_text else final_text
                self._messages.append({"role": "assistant", "content": persisted_text})
                if self.chat_manager:
                    cid = self.chat_manager.get_current_chat()
                    if cid:
                        self.chat_manager.add_assistant_message(cid, persisted_text)
            elif not self._cancelled:
                from distr.core.agent.services.llm.action_claim_guard import EMPTY_RESPONSE_FALLBACK

                done_text = "Done" if tools_executed else EMPTY_RESPONSE_FALLBACK
                final_text = done_text
                if self._speaker_enabled and not getattr(self, '_is_telegram_request', False):
                    await self.push_frame(TextFrame(text=done_text), self._pipeline_direction)
                if self.event_queue:
                    self.event_queue.put(('chat_stream_token', {'token': done_text}), block=False)
                self._messages.append({"role": "assistant", "content": done_text})
                if self.chat_manager:
                    cid = self.chat_manager.get_current_chat()
                    if cid:
                        self.chat_manager.add_assistant_message(cid, done_text)

        except asyncio.CancelledError as stop:
            if remote_request_id:
                remote_cancelled = True
                full_content = final_text = ""
            if "watch" in locals():
                await watch.record_stop("interrupted", chat_id)
            logger.warning("Anthropic: _generate_response cancelled (%.3fs)", _time.time() - _t0)
            if remote_request_id:
                task = asyncio.current_task()
                # A cancelled provider await does not cancel the owning response task.
                provider_stopped = not isinstance(stop, ProgressStopped) or stop.report.get("run_status") in {
                    "stale", "wedged_tool", "run_cap", "round_limit",
                }
                if owns_request() and not self._cancelled and task and not task.cancelling() and provider_stopped:
                    final_text = "This request stopped before I could verify a result. Please try again or narrow what you want me to check."
                    self._messages.append({"role": "assistant", "content": final_text})
                    if self.chat_manager and chat_id:
                        try:
                            self.chat_manager.add_assistant_message(chat_id, final_text)
                        except Exception:
                            logger.debug("Could not save remote stop notice", exc_info=True)
            if self.event_queue and owns_request():
                self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
            return
        except Exception as e:
            if "watch" in locals():
                await watch.record_stop("crashed", chat_id)
            logger.error("Error in AnthropicLLMService._generate_response (%.3fs): %s",
                         _time.time() - _t0, e, exc_info=True)
            final_text = await self._surface_model_error(e, operation="generate an Anthropic response")
        finally:
            wf = getattr(self, "_active_waterfall", None)
            if wf is not None:
                wf.finish()
                self._active_waterfall = None
            logger.info("Anthropic: total generation: %.3fs", _time.time() - _t0)
            if owns_request():
                if not remote_cancelled or final_text:
                    self._emit_telegram_response(full_content, final_text)
                self._cleanup_telegram_flags()
                await self.push_frame(LLMFullResponseEndFrame(), self._pipeline_direction)
                if self.event_queue:
                    self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
                    current_chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                    if current_chat_id:
                        self.event_queue.put(('chat_stream_finished', {
                            'chat_id': current_chat_id,
                            'response_text': final_text or full_content or '',
                        }), block=False)

    def _build_anthropic_messages(self):
        """Convert internal messages to Anthropic format."""
        anthropic_messages = []
        for msg in self._messages:
            role = msg.get("role")
            content = msg.get("content")
            if role == "system":
                continue
            elif role == "user":
                anthropic_messages.append({"role": "user", "content": content})
            elif role == "assistant":
                # Strip foreign/legacy thinking blocks so model switches never leak
                # another model's reasoning trace as plain assistant text.
                if isinstance(content, list):
                    cleaned_blocks = [
                        b for b in content
                        if not (isinstance(b, dict) and b.get("type") in {"thinking", "redacted_thinking", "reasoning"})
                    ]
                    anthropic_messages.append({"role": "assistant", "content": cleaned_blocks or ""})
                else:
                    anthropic_messages.append({"role": "assistant", "content": content or ""})
            elif role == "tool":
                anthropic_messages.append({
                    "role": "user",
                    "content": f"[Tool {msg.get('name', '')} result: {content}]",
                })
        if len(anthropic_messages) > 50:
            anthropic_messages = anthropic_messages[-50:]
        return anthropic_messages

    def _get_anthropic_tools(self, last_user_msg=""):
        """Get tools in Anthropic format, using frozen KV core prefix when enabled."""
        from distr.core.agent.services.llm.kv_prompt_compiler import (
            build_domain_tool_hints_block,
            include_live_lookup_provider_tools,
            is_kv_frozen_tools_enabled,
            select_frozen_and_hinted_tools,
        )

        tools_dict = getattr(self, "_tools_dict", None) or {}
        if is_kv_frozen_tools_enabled(self):
            frozen_core, hinted_domain, all_effective = select_frozen_and_hinted_tools(
                self, last_user_msg
            )
            provider_tools = include_live_lookup_provider_tools(
                frozen_core, tools_dict, last_user_msg
            )
            provider_names = {str(getattr(tool, "name", "") or "") for tool in provider_tools}
            hinted_domain = [
                tool for tool in hinted_domain
                if str(getattr(tool, "name", "") or "") not in provider_names
            ]
            if all_effective is not None:
                effective_names = {str(getattr(tool, "name", "") or "") for tool in all_effective}
                for tool in provider_tools:
                    name = str(getattr(tool, "name", "") or "")
                    if name and name not in effective_names:
                        all_effective.append(tool)
                        effective_names.add(name)
            self._pending_domain_tool_hints = build_domain_tool_hints_block(hinted_domain)
            self._effective_tools_for_guards = (
                convert_tools_to_anthropic_format(all_effective) if all_effective else None
            )
            self._last_frozen_tool_counts = (len(frozen_core), len(hinted_domain))
            anthropic_tools = convert_tools_to_anthropic_format(provider_tools)
            return anthropic_tools if anthropic_tools else None

        self._pending_domain_tool_hints = ""
        self._effective_tools_for_guards = None
        filtered = self._get_filtered_tools(last_user_msg)
        filtered = include_live_lookup_provider_tools(filtered, tools_dict, last_user_msg)
        if not filtered:
            return None
        anthropic_tools = convert_tools_to_anthropic_format(filtered)
        if not isinstance(anthropic_tools, list) or not anthropic_tools:
            return None
        self._last_frozen_tool_counts = (len(anthropic_tools), 0)
        return anthropic_tools

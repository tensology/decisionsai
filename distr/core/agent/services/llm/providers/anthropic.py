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



def convert_tools_to_anthropic_format(tools: List) -> List[Dict[str, Any]]:
    """Convert LangChain tools to Anthropic tool format."""
    anthropic_tools = []
    for tool in tools:
        try:
            if hasattr(tool, 'args_schema') and tool.args_schema:
                schema = (
                    tool.args_schema.model_json_schema()
                    if hasattr(tool.args_schema, 'model_json_schema')
                    else tool.args_schema.schema()
                )
                properties = schema.get('properties', {})
                required = schema.get('required', [])
            else:
                properties = {}
                required = []

            anthropic_tools.append({
                "name": tool.name,
                "description": tool.description or f"Tool: {tool.name}",
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            })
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
        self.client = AsyncAnthropic(api_key=api_key)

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

                if isinstance(system_message, dict) and system_message.get("static_prefix"):
                    cached_system = [
                        {
                            "type": "text",
                            "text": str(system_message["static_prefix"]),
                            "cache_control": dict(cache_control),
                        }
                    ]
                    if system_message.get("dynamic_suffix"):
                        cached_system.append({"type": "text", "text": str(system_message["dynamic_suffix"])})
                else:
                    sys_text = system_message["content"] if isinstance(system_message, dict) else str(system_message or "")
                    cached_system = (
                        [{"type": "text", "text": sys_text, "cache_control": dict(cache_control)}]
                        if sys_text
                        else ""
                    )
                create_kwargs = dict(
                    model=self._model_name, max_tokens=4096,
                    system=cached_system, messages=anthropic_messages,
                    stream=True,
                )
                if anthropic_tools:
                    cached_tools = sorted((dict(t) for t in anthropic_tools), key=lambda t: str(t.get("name") or ""))
                    cached_tools[-1]["cache_control"] = dict(cache_control)
                    create_kwargs["tools"] = cached_tools

                logger.info("Anthropic round %d: %d messages, tools=%s",
                            round_num, len(anthropic_messages), bool(anthropic_tools))

                try:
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

                    if event.type == "content_block_start":
                        if event.content_block.type == "tool_use":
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
                            round_text += delta.text
                            from distr.core.agent.services.llm.text_utils import normalize_stream_token_dashes
                            clean_delta = normalize_stream_token_dashes(delta.text)
                            # Only push to TTS if no tool use detected (don't read "I'll search for that")
                            if self._speaker_enabled and not tool_use_detected and not getattr(self, '_is_telegram_request', False):
                                await self.push_frame(TextFrame(text=clean_delta), self._pipeline_direction)
                            if self.event_queue:
                                self.event_queue.put(('chat_stream_token', {'token': clean_delta}), block=False)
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
                        if detect_unverified_action_claim(
                            last_user_text, full_content, available_tools=anthropic_tools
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

                # Execute each tool
                watch.rounds = round_num
                tool_results = []
                for tu in tool_use_blocks:
                    tool = self._tools_dict.get(tu["name"])
                    if tool:
                        try:
                            logger.info("🔧 Anthropic tool: %s (round %d)", tu["name"], round_num)
                            safe_input = self._normalize_tool_kwargs(tool, tu["input"])
                            user_text = self._last_user_message_text()
                            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                            from distr.core.agent.tool_audit import record_tool_execution, record_tool_start

                            block_reason = tool_execution_block_reason(
                                self, tu["name"], safe_input, user_text
                            )
                            if block_reason:
                                record_tool_execution(
                                    chat_id,
                                    tu["name"],
                                    block_reason,
                                    "failed",
                                    event_queue=self.event_queue,
                                    metadata={"arguments": sanitized_tool_arguments(safe_input)},
                                )
                                tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": block_reason})
                                continue
                            record_tool_start(
                                chat_id,
                                tu["name"],
                                metadata={"arguments": sanitized_tool_arguments(safe_input)},
                            )
                            loop = asyncio.get_running_loop()
                            watch.rounds = round_num
                            result = await watch.wait(loop.run_in_executor(
                                None, lambda t=tool, inp=safe_input: t._run(**inp)
                            ), calls=[{"name": tu["name"], "input": safe_input}], chat_id=chat_id)
                            tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": str(result)})
                            record_tool_execution(
                                chat_id,
                                tu["name"],
                                str(result),
                                "completed",
                                event_queue=self.event_queue,
                                metadata={"arguments": sanitized_tool_arguments(safe_input)},
                            )
                            watch.rounds = round_num + 1
                            remember_successful_tool_call(
                                self, tu["name"], safe_input, user_text, result
                            )
                        except Exception as e:
                            err_content = f"Error: {e}"
                            tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": err_content})
                            chat_id = self.chat_manager.get_current_chat() if self.chat_manager else None
                            from distr.core.agent.tool_audit import record_tool_execution
                            record_tool_execution(chat_id, tu["name"], err_content, "failed", event_queue=self.event_queue)
                    else:
                        tool_results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": f"Tool '{tu['name']}' not found"})

                # Add tool results as user message and loop
                anthropic_messages.append({"role": "user", "content": tool_results})
                # Reset for next round
                full_content = ""

            if self._cancelled:
                await watch.record_stop("interrupted", chat_id)

            # --- Save final response ---
            if final_text:
                self._messages.append({"role": "assistant", "content": final_text})
                if self.chat_manager:
                    cid = self.chat_manager.get_current_chat()
                    if cid:
                        self.chat_manager.add_assistant_message(cid, final_text)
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
        """Get tools in Anthropic format, filtered by semantic retrieval.

        Uses the shared _get_filtered_tools to narrow the tool set per query,
        then converts to Anthropic's expected format.
        """
        filtered = self._get_filtered_tools(last_user_msg)
        if not filtered:
            return None
        anthropic_tools = convert_tools_to_anthropic_format(filtered)
        if not isinstance(anthropic_tools, list) or not anthropic_tools:
            return None
        return anthropic_tools

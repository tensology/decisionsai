"""Tool-call execution chaining and post-tool completion mixin extracted from openai_compat.py."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time

from distr.core.agent.libs import (
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TextFrame,
)
from distr.core.agent.services.llm.computer_use_guard import build_computer_use_execution_decisions
from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    sanitized_tool_arguments,
    tool_execution_block_reason,
)
from distr.core.agent.services.llm.tool_format import split_multimodal_tool_result

logger = logging.getLogger(__name__)


class ToolChainingMixin:
    """Handles tool-call waves, progress/approval guards, and post-tool completion."""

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
                    type(self)._log_skipped_tool(self, chat_id, func_name, func_args, result_str, "visual_target_guard")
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
                type(self)._log_skipped_tool(self, chat_id, func_name, func_args, result_str, "computer_use_guard")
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

                    matched_args, arg_error = self._normalize_tool_kwargs_for_execution(matched, dict(func_args))
                    if arg_error:
                        resp = {
                            "tool_call_id": tc["id"],
                            "role": "tool",
                            "name": "call_domain_tool" if wire_name == "call_domain_tool" else matched.name,
                            "content": arg_error,
                        }
                        self._messages.append(resp)
                        continue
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
                    type(self)._log_skipped_tool(
                        self, chat_id, func_name, func_args, f"Tool '{func_name}' not found", "unknown_tool"
                    )
                    resp = {"tool_call_id": tc["id"], "role": "tool", "name": resp_wire_name,
                            "content": f"Error: Tool '{func_name}' not found"}

            self._messages.append(resp)
            if wf is not None:
                wf.record_tool_wave([func_name], parallel=False, duration_ms=(time.perf_counter() - t_wave) * 1000.0)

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

        from distr.core.agent.services.llm import openai_compat as _oc

        if _oc.OpenAICompatibleLLMService._is_direct_speech_tool_ack(last_tool_name, tool_result_text):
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
            await self._push_pipeline_frame(_oc.TextFrame(text=tts_text))
            fallback = natural_ack or tool_result_text
        else:
            await self._push_pipeline_frame(LLMFullResponseStartFrame())
            await self._push_pipeline_frame(_oc.TextFrame(text=generic_ack))
            fallback = generic_ack

        await self._push_pipeline_frame(LLMFullResponseEndFrame())

        if self.chat_manager:
            chat = self.chat_manager.get_current_chat()
            if chat:
                self.chat_manager.add_assistant_message(chat, fallback)
        self._messages.append({"role": "assistant", "content": fallback})
        return True

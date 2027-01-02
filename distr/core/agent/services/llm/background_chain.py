"""
Background Chain Runner — executes multi-step tool chains off the main conversation.

When the LLM calls tools that produce [ACTION REQUIRED] (indicating a chain),
the first round executes inline. If the chain needs more rounds, we dispatch
the remaining work to a background asyncio task. This frees the main conversation
so the user can continue talking while the chain runs.

Architecture:
  1. _generate_response() executes round 1 inline (fast — just tool execution)
  2. If [ACTION REQUIRED] detected → dispatch remaining rounds to BackgroundChainRunner
  3. Main generation returns immediately (user can talk again)
  4. BackgroundChainRunner runs the tool loop in isolation
  5. On completion: announces result via TTS, appends to chat history
  6. On cancellation: stops cleanly, no partial state

The runner works on a COPY of messages — it does not mutate self._messages during
execution. Results are only merged back when the chain completes successfully.
"""

import asyncio
import json
import logging
from typing import Optional

from distr.core.agent.services.llm.tool_execution_policy import (
    remember_successful_tool_call,
    sanitized_tool_arguments,
    tool_execution_block_reason,
)

logger = logging.getLogger(__name__)


class BackgroundChainRunner:
    """Runs a multi-step tool chain in the background, isolated from the main conversation."""

    def __init__(self, service, messages_snapshot: list, tools_list: list,
                 chat_id: Optional[int] = None, event_queue=None, *, max_tool_rounds: int | None = None,
                 progress_watch=None, read_guard=None):
        """
        Args:
            service: The LLM service instance (for tool access, API calls, etc.)
            messages_snapshot: Copy of the message history at the time of dispatch
            tools_list: OpenAI-format tool definitions for LLM follow-up calls
            chat_id: Current chat ID for audit/history
            event_queue: Event queue for UI updates
        """
        self.service = service
        self.messages = messages_snapshot  # Our own copy — we mutate this
        self._attached_image = getattr(service, "_uploaded_image_path", None)
        self.tools_list = tools_list
        self.chat_id = chat_id
        self.event_queue = event_queue
        self.task: Optional[asyncio.Task] = None
        self.cancelled = False
        self._round_num = 0
        self.max_tool_rounds = max_tool_rounds
        self._progress_watch = progress_watch
        self._read_guard = read_guard

    async def run(self, initial_content: str, initial_tool_results: list):
        try:
            result = await self._run(initial_content, initial_tool_results)
            if self.cancelled and self._progress_watch:
                await self._progress_watch.record_stop("interrupted", self.chat_id)
            return result
        except asyncio.CancelledError:
            if getattr(self, "_progress_watch", None):
                await self._progress_watch.record_stop("interrupted", self.chat_id)
            raise
        except Exception:
            if getattr(self, "_progress_watch", None):
                await self._progress_watch.record_stop("crashed", self.chat_id)
            raise

    async def _run(self, initial_content: str, initial_tool_results: list):
        """Execute the chain starting from round 2 (round 1 already ran inline).

        Args:
            initial_content: The LLM's initial response text (may be empty)
            initial_tool_results: List of tool result messages from round 1
        """
        self._round_num = 1  # Round 1 was inline
        from distr.core.agent.loop_guard import (
            ReadLoopGuard,
            observe_tool_calls,
            observe_tool_results,
            record_round_limit,
            silent_budget_instruction,
            stop_instruction,
        )
        from distr.core.agent.services.llm.kv_prompt_compiler import unwrap_openai_tool_calls_view
        from distr.core.chat_turns import resolve_active_chat_turn_row_id
        from distr.core.workflow.run_limits import run_limits_for_chat

        read_guard = self._read_guard or ReadLoopGuard.for_chat()

        from dataclasses import replace
        from distr.core.project_cli_backends.progress_watch import ProgressWatch

        limits = self._progress_watch.limits if self._progress_watch else await asyncio.to_thread(run_limits_for_chat, self.chat_id)
        cap = self.max_tool_rounds if self.max_tool_rounds is not None else limits.tool_rounds
        watch = self._progress_watch or await asyncio.to_thread(ProgressWatch.for_chat, replace(limits, tool_rounds=cap), self.chat_id)
        self._progress_watch = watch
        watch.rounds = 1
        turn_id = await asyncio.to_thread(resolve_active_chat_turn_row_id, self.chat_id) if self.chat_id else None

        # Tool results from round 1 are already in self.messages
        full_content = initial_content or ""

        logger.info("BackgroundChain: Starting (round 1 was inline, resuming from round 2)")

        while not self.cancelled:
            from distr.core.agent.services.llm.tool_format import (
                enforce_user_interrupt_reply_truth,
                extract_actuator_user_interrupt,
            )

            actuator_interrupt = extract_actuator_user_interrupt(self.messages)
            if actuator_interrupt is not None:
                await self._announce_result(enforce_user_interrupt_reply_truth("", actuator_interrupt))
                return

            # Feed tool results back to LLM
            follow_up_content, follow_up_tool_calls = await watch.wait(self._process_follow_up(), chat_id=self.chat_id)
            if self.cancelled:
                return

            full_content = follow_up_content or ""

            # If LLM returned text but no more tool calls — we're done
            if not follow_up_tool_calls and full_content:
                from distr.core.agent.tools.vision.turn_image import image_error_reply
                full_content = image_error_reply(self.messages) or full_content
                await self._announce_result(full_content)
                return

            # If LLM returned nothing — we're done
            if not follow_up_tool_calls and not full_content:
                await self._announce_result("Done")
                return

            if self._round_num >= cap:
                names = [str((call.get("function") or {}).get("name") or "") for call in follow_up_tool_calls]
                notice = await asyncio.to_thread(record_round_limit, self.chat_id if turn_id else None,
                                                 cap, names, turn_id=turn_id, watch=watch)
                await self._announce_result(notice)
                return

            self._round_num += 1
            logger.info("BackgroundChain: Round %d/%d", self._round_num, cap)

            # Execute the next round of tool calls
            self.messages.append({
                "role": "assistant",
                "content": full_content or None,
                "tool_calls": follow_up_tool_calls,
            })

            tool_results = await watch.wait(self._execute_tools(follow_up_tool_calls, full_content),
                                            calls=follow_up_tool_calls, chat_id=self.chat_id)

            unwrapped_calls = unwrap_openai_tool_calls_view(follow_up_tool_calls)
            verdict = observe_tool_calls(read_guard, unwrapped_calls)
            if verdict != "stop":
                res_verdict = observe_tool_results(
                    read_guard, self.messages, last_n=max(1, len(unwrapped_calls or []))
                )
                if res_verdict in ("stop", "silent_budget"):
                    verdict = res_verdict
            if verdict == "nudge":
                logger.info(
                    "BackgroundChain: read-loop guard nudge after %d reads",
                    read_guard.consecutive_reads,
                )
                self.messages.append({"role": "user", "content": read_guard.nudge_message()})
            elif verdict == "silent_budget":
                logger.warning(
                    "BackgroundChain: silent work budget reached: %s",
                    read_guard.reason,
                )
                self.messages.append({"role": "user", "content": silent_budget_instruction(read_guard)})
                self.tools_list = None
            elif verdict == "stop":
                logger.warning(
                    "BackgroundChain: read-loop guard stopped tool use: %s",
                    read_guard.reason,
                )
                self.messages.append({"role": "user", "content": stop_instruction(read_guard)})
                self.tools_list = None

            # Check for auto-send to Telegram
            await self._auto_send_file_to_telegram()

            # Update for next iteration
            # tool results are already appended in _execute_tools
            full_content = ""
            # Loop continues...

    async def _process_follow_up(self):
        """Make a follow-up LLM call with tool results. Returns (content, tool_calls)."""
        if self.cancelled:
            return "", []

        # Use the service's _prepare_api_messages with our message list
        # We temporarily swap self._messages so _prepare_api_messages uses ours.
        # This is safe because: (1) the swap is in a try/finally, (2) background chains
        # are cancelled in process_chat_input before any new generation starts,
        # so the main agent never reads our swapped messages.
        original_messages = self.service._messages
        self.service._messages = self.messages
        try:
            validated_messages = self.service._prepare_api_messages()
        finally:
            self.service._messages = original_messages

        stream = await self.service._call_stream(validated_messages, tools_list=self.tools_list, max_retries=3)

        content = ""
        tool_calls = []
        current_tc = None

        async def _inner():
            nonlocal content, tool_calls, current_tc
            tool_call_detected = False
            async for chunk in stream:
                if self.cancelled:
                    break
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta

                if delta.tool_calls:
                    tool_call_detected = True
                    for tc_chunk in delta.tool_calls:
                        chunk_id = getattr(tc_chunk, "id", None)
                        chunk_fn = getattr(tc_chunk, "function", None)
                        chunk_name = getattr(chunk_fn, "name", None) if chunk_fn else None
                        chunk_args = getattr(chunk_fn, "arguments", None) if chunk_fn else None
                        if chunk_id and (not current_tc or current_tc["id"] != chunk_id):
                            if current_tc:
                                tool_calls.append(current_tc)
                            current_tc = {
                                "id": chunk_id,
                                "type": "function",
                                "function": {"name": chunk_name or "", "arguments": chunk_args or ""},
                            }
                        elif current_tc:
                            if chunk_name:
                                current_tc["function"]["name"] = chunk_name
                            if chunk_args:
                                current_tc["function"]["arguments"] += chunk_args

                if delta.content:
                    content += delta.content
                    # Don't stream to TTS during background chain — we'll announce at the end

        try:
            if getattr(self, "_progress_watch", None) is not None:
                await _inner()
            else:
                await asyncio.wait_for(_inner(), timeout=60.0)
        except (asyncio.TimeoutError, TimeoutError):
            logger.warning("BackgroundChain: Follow-up stream timed out after 60s")

        if current_tc:
            tool_calls.append(current_tc)

        # Parse text-encoded tool calls
        if not tool_calls and content and '<tool_call>' in content:
            parsed = self.service._parse_text_tool_calls(content)
            if parsed:
                tool_calls = parsed
                content = content # Keep content for context

        return content, tool_calls

    async def _execute_tools(self, tool_calls, full_content: str):
        """Execute tool calls and append results to self.messages."""
        if self.cancelled:
            return []

        last_user_message = ""
        for msg in reversed(self.messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                last_user_message = content if isinstance(content, str) else str(content)
                break

        results = []
        for tc in tool_calls:
            func_name = tc["function"]["name"]
            try:
                func_args = json.loads(tc["function"]["arguments"])
            except (json.JSONDecodeError, TypeError):
                func_args = {}

            logger.info("🔧 BackgroundChain tool: %s", func_name)

            if last_user_message:
                func_args["last_user_message"] = last_user_message
            if getattr(self.service, '_is_telegram_request', False):
                func_args.setdefault("is_telegram_request", True)

            # Execute the tool
            result = None
            if func_name in self.service._tools_dict:
                tool = self.service._tools_dict[func_name]
                status = "completed"
                block_reason = tool_execution_block_reason(
                    self.service, func_name, func_args, last_user_message
                )
                if block_reason:
                    if self.chat_id:
                        from distr.core.agent.tool_audit import record_tool_execution

                        record_tool_execution(
                            self.chat_id,
                            func_name,
                            block_reason,
                            "failed",
                            event_queue=self.event_queue,
                            metadata={"arguments": sanitized_tool_arguments(func_args)},
                        )
                    result = block_reason
                    result_str = str(result)
                    self.messages.append({
                        "tool_call_id": tc["id"],
                        "role": "tool",
                        "name": func_name,
                        "content": result_str,
                    })
                    results.append(result)
                    continue
                if self.chat_id:
                    from distr.core.agent.tool_audit import record_tool_start

                    record_tool_start(
                        self.chat_id,
                        func_name,
                        metadata={
                            "background": True,
                            "arguments": sanitized_tool_arguments(func_args),
                        },
                    )
                try:
                    from distr.core.agent.tools.vision.turn_image import with_turn_image
                    safe_func_args, arg_error = self.service._normalize_tool_kwargs_for_execution(
                        tool, with_turn_image(self.service, tool, func_args, captured=getattr(self, "_attached_image", None))
                    )
                    if arg_error:
                        result = arg_error
                        status = "failed"
                    else:
                        from distr.core.agent.tool_timeout import (
                            await_blocking_tool,
                            timeout_seconds_for_tool,
                        )

                        timeout_seconds = timeout_seconds_for_tool(self.service, func_name, safe_func_args)
                        result = await await_blocking_tool(
                            lambda t=tool, a=safe_func_args: t._run(**a),
                            timeout_seconds=timeout_seconds,
                            tool_name=func_name,
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    result = f"Error executing tool: {e}"
                    status = "failed"
                    logger.error("BackgroundChain tool %s error: %s", func_name, e, exc_info=True)

                # Record audit
                if self.chat_id:
                    from distr.core.agent.tool_audit import record_tool_execution
                    record_tool_execution(
                        self.chat_id, func_name, str(result)[:2000], status,
                        event_queue=self.event_queue,
                        metadata={"arguments": sanitized_tool_arguments(func_args)},
                    )
                if status == "completed":
                    remember_successful_tool_call(
                        self.service, func_name, func_args, last_user_message, result
                    )
            else:
                # Try fuzzy match
                matched = self.service._fuzzy_match_tool(func_name) if hasattr(self.service, '_fuzzy_match_tool') else None
                if matched:
                    try:
                        matched_args = json.loads(tc["function"].get("arguments", "{}"))
                    except (json.JSONDecodeError, TypeError):
                        matched_args = {}
                    block_reason = tool_execution_block_reason(
                        self.service, matched.name, matched_args, last_user_message
                    )
                    if block_reason:
                        result = block_reason
                        if self.chat_id:
                            from distr.core.agent.tool_audit import record_tool_execution

                            record_tool_execution(
                                self.chat_id,
                                matched.name,
                                block_reason,
                                "failed",
                                event_queue=self.event_queue,
                                metadata={"arguments": sanitized_tool_arguments(matched_args)},
                            )
                        result_str = str(result)
                        self.messages.append({
                            "tool_call_id": tc["id"],
                            "role": "tool",
                            "name": matched.name,
                            "content": result_str,
                        })
                        results.append(result)
                        continue
                    if self.chat_id:
                        from distr.core.agent.tool_audit import record_tool_start

                        record_tool_start(
                            self.chat_id,
                            matched.name,
                            instruction_hint=f"Matched from {func_name}",
                            metadata={
                                "background": True,
                                "arguments": sanitized_tool_arguments(matched_args),
                            },
                        )
                    try:
                        from distr.core.agent.tools.vision.turn_image import with_turn_image
                        matched_args, arg_error = self.service._normalize_tool_kwargs_for_execution(
                            matched, with_turn_image(self.service, matched, matched_args, captured=getattr(self, "_attached_image", None))
                        )
                        result = arg_error or matched._run(**matched_args)
                    except Exception as e:
                        result = f"Error: {e}"
                    if self.chat_id:
                        from distr.core.agent.tool_audit import record_tool_execution

                        record_tool_execution(
                            self.chat_id,
                            matched.name,
                            str(result)[:2000],
                            "failed" if str(result).lower().startswith("error") else "completed",
                            event_queue=self.event_queue,
                            metadata={"arguments": sanitized_tool_arguments(matched_args)},
                        )
                    remember_successful_tool_call(
                        self.service, matched.name, matched_args, last_user_message, result
                    )
                else:
                    result = f"Error: Tool '{func_name}' not found'"

            result_str = str(result) if result is not None else ""
            resp = {"tool_call_id": tc["id"], "role": "tool", "name": func_name, "content": result_str}
            self.messages.append(resp)
            results.append(result)

        return results

    async def _auto_send_file_to_telegram(self):
        """Try auto-sending file to Telegram if applicable."""
        if not getattr(self.service, '_is_telegram_request', False):
            return False
        try:
            return await self.service._auto_send_file_to_telegram()
        except Exception as e:
            logger.debug("BackgroundChain auto-send error: %s", e)
            return False

    async def _announce_result(self, content: str):
        """Announce the chain result via TTS and save to chat history."""
        if self.cancelled:
            return

        if not content or not content.strip():
            logger.info("BackgroundChain: Completed — nothing to announce (empty content)")
            return

        logger.info("BackgroundChain: Completed — announcing result (%d chars)", len(content))

        # Clean content for TTS
        from distr.core.agent.services.llm.text_utils import clean_text_for_tts
        cleaned = clean_text_for_tts(content)

        # 1. Announce via TTS
        # Must use event_queue (not signal_manager) because the agent runs in a
        # subprocess. Qt signals don't cross process boundaries, and cross-thread
        # signal delivery requires a running Qt event loop (agent uses asyncio.run).
        if self.service._speaker_enabled and not getattr(self.service, '_is_telegram_request', False):
            try:
                from distr.core.signals import speak_text_directly_event_queue
                from distr.core.agent.services.tts.sentence_split import cap_spoken_text

                # Never slice mid-sentence: a raw [:500] cut a 668-char reply off
                # mid-word. Long reports are still capped, but only at a sentence end.
                speak_text_directly_event_queue(cap_spoken_text(cleaned))
            except Exception as e:
                logger.debug("BackgroundChain TTS announcement error: %s", e)

        # 2. Add to chat history and notify UI across the agent subprocess boundary
        chat_id = self.chat_id or (
            self.service.chat_manager.get_current_chat()
            if getattr(self.service, "chat_manager", None)
            else None
        )
        if getattr(self.service, "chat_manager", None) and chat_id:
            try:
                chat_row_id = self.service.chat_manager.add_assistant_message(chat_id, cleaned)
                if self.event_queue:
                    self.event_queue.put(
                        (
                            "chat_message_added",
                            {
                                "chat_id": chat_id,
                                "role": "assistant",
                                "content": cleaned,
                                "chat_row_id": chat_row_id,
                            },
                        ),
                        block=False,
                    )
                    self.event_queue.put(("chat_updated", {"chat_id": chat_id}), block=False)
                else:
                    from distr.core.signals import signal_manager

                    signal_manager.chat_message_added.emit(
                        chat_id, "assistant", cleaned, chat_row_id
                    )
                    signal_manager.chat_updated.emit(chat_id)
            except Exception as e:
                logger.debug("BackgroundChain chat history error: %s", e)

        # 3. Merge our messages into the main service's message history
        # Only append the final assistant message — intermediate tool chatter is noise
        if hasattr(self.service, "_messages") and isinstance(self.service._messages, list):
            self.service._messages.append({"role": "assistant", "content": cleaned})

        # 4. Handle Telegram response
        if getattr(self.service, '_is_telegram_request', False):
            self.service._telegram_fallback_text = content[:2000]

        # 5. Record durable turn completion in chat_turn_events
        if chat_id:
            try:
                from distr.core.chat_turns import terminal_turn

                terminal_turn(int(chat_id), "turn_completed", summary=cleaned)
            except Exception as e:
                logger.debug("BackgroundChain terminal_turn error: %s", e)

        # 6. Send typing indicator off and finalize the active chat stream once
        emit_finished = getattr(self.service, "_emit_chat_stream_finished", None)
        stream_emitted = False
        if callable(emit_finished):
            try:
                stream_emitted = bool(emit_finished(cleaned))
            except Exception:
                stream_emitted = False
        if self.event_queue:
            try:
                self.event_queue.put(('typing_indicator_changed', {'show': False}), block=False)
                if chat_id and not stream_emitted:
                    self.event_queue.put(
                        ('chat_stream_finished', {'chat_id': chat_id, 'response_text': cleaned}),
                        block=False,
                    )
            except Exception:
                pass

    def cancel(self):
        """Cancel the background chain."""
        self.cancelled = True
        if self.task and not self.task.done():
            self.task.cancel()
        logger.info("BackgroundChain: Cancelled at round %d", self._round_num)

    @staticmethod
    def has_action_required(messages: list) -> bool:
        """Check if any recent tool result contains [ACTION REQUIRED]."""
        for msg in reversed(messages):
            if msg.get("role") == "tool":
                content = msg.get("content", "")
                if "[ACTION REQUIRED" in content:
                    return True
        return False

    @staticmethod
    def is_multi_tool_chain(tool_calls: list) -> bool:
        """Heuristic: does this look like a multi-step chain?

        Triggers:
        - Tools known to produce chains (screenshot_analyzer with capture_only,
          execute_code, pi_agent)
        - Multiple tool calls that suggest a sequence
        """
        chain_tool_names = {
            'execute_code', 'pi_agent', 'file_converter', 'kanban_ticket',
        }
        for tc in tool_calls:
            func_name = tc.get("function", {}).get("name", "")
            if func_name in chain_tool_names:
                return True
            # screenshot_analyzer is chain-prone ONLY in capture_only mode
            # (screenshot artifact needs routing to follow-up tools). Normal
            # vision interactions should stay inline so users get precise
            # action feedback instead of generic background "Done."
            if func_name == 'screenshot_analyzer':
                try:
                    args = json.loads(tc.get("function", {}).get("arguments", "{}"))
                    if args.get("capture_only"):
                        return True
                except (json.JSONDecodeError, TypeError):
                    pass
        return len(tool_calls) > 1

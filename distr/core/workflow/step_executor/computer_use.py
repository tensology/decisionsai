"""ComputerUseStepMixin methods for StepExecutorMixin."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from distr.core.db import get_session
from distr.core.db.workflow import (
    AutoWorkflow,
    AutoWorkflowRun,
    AutoWorkflowStep,
    AutoWorkflowStepResult,
)
from distr.core.kanban.result_packet import summarize_packet_for_step_context

from ._runtime import se as _se

logger = logging.getLogger("distr.core.workflow.step_executor")
from .helpers import (
    _agent_result_passed,
    _computer_use_cancelled,
    _consume_qualification_fault,
    _dict_or_empty,
    _exclude_proven_unhealthy_retry_candidates,
    _is_interpreter_shutdown_error,
    _planning_handoff_contract_complete,
    _project_python_runtime_hint,
    _read_only_ticket_requires_test_runtime,
    _requested_execution_is_read_only,
    _result_reports_needs_input,
    _route_required_capabilities,
    _route_selection_reason_safe,
    _ticket_requires_read_only_execution,
    _worker_result_safety_issue,
    _workflow_run_cancelled,
    capture_ui_screenshot,
)


class ComputerUseStepMixin:
    _CU_KEYWORDS = (
        "click", "type ", "type in", "press ", "scroll", "drag",
        "open app", "launch app", "navigate to", "go to url",
        "fill in", "fill out", "submit form", "log in", "login",
        "screenshot", "screen", "window", "button", "checkbox",
        "on screen", "on my screen", "in the app", "in the browser",
    )
    _CU_DECIDE_PROMPT = """\
You are a GUI automation agent. Your goal is: {goal}

Previous actions ({n} so far):
{history}

Look at the current screenshot and decide the single next action.
Prefer OS window ops (list/focus/launch/set_bounds) over clicking title bars or dragging windows.

Respond with ONLY a JSON object — no text before or after it:

If you need to see open windows:
  {{"type":"list_windows","description":"listing windows"}}

If you need to bring a window forward:
  {{"type":"focus","pid":123,"description":"focus Terminal"}}
  {{"type":"focus","process_name":"Terminal","description":"focus Terminal"}}

If you need to open an app:
  {{"type":"launch","executable":"TextEdit","description":"open TextEdit"}}

If you need to move, resize, or snap a window:
  {{"type":"set_bounds","process_name":"Terminal","snap":"left","description":"snap Terminal left"}}
  {{"type":"set_bounds","pid":123,"x":0,"y":0,"w":800,"h":600,"description":"place window"}}

If you need to wait for a UI element:
  {{"type":"wait","name":"Save","timeout":10000,"description":"wait for Save"}}

If you need to click, double-click, or right-click something:
  {{"type":"click","description":"what you're clicking","norm_x":0.5,"norm_y":0.3}}
  {{"type":"double_click","description":"open item","norm_x":0.5,"norm_y":0.3}}
  {{"type":"right_click","description":"open context menu","norm_x":0.5,"norm_y":0.3}}

If you need to drag (draw on canvas, scrub timeline, move element):
  {{"type":"drag","from_norm_x":0.2,"from_norm_y":0.5,"to_norm_x":0.6,"to_norm_y":0.5,"description":"drag from A to B"}}

If you need to type text:
  {{"type":"type","text":"the text to type","description":"typing into X"}}

If you need to press keys:
  {{"type":"keys","keys":"cmd,s","description":"save the file"}}

If you need to scroll:
  {{"type":"scroll","direction":"down","norm_x":0.5,"norm_y":0.5,"description":"scrolling the list"}}

If you want to draw a live transparent annotation on screen (label, box, arrow, checklist) or clear annotations:
  {{"type":"annotate","kind":"label","text":"Top match","norm_x":0.5,"norm_y":0.2,"color":"cyan","description":"label match"}}
  {{"type":"clear_annotations","description":"clear screen overlays"}}

If multiple obvious micro-actions can be executed safely in sequence without waiting for a new screenshot (up to 6):
  {{"type":"batch","description":"click field, type text, press enter","actions":[{{"type":"click","norm_x":0.4,"norm_y":0.2}},{{"type":"type","text":"hello"}},{{"type":"keys","keys":"return"}}]}}

If the goal is fully achieved:
  {{"type":"finished","reason":"brief description of what was accomplished"}}

If you genuinely cannot proceed (error, wrong app, blocked):
  {{"type":"stuck","reason":"what is wrong and why you cannot continue"}}

IMPORTANT: norm_x and norm_y are 0.0–1.0 fractions of screen width/height.\
"""

    def _run_computer_use(
        self,
        step_data: Dict[str, Any],
        config: dict,
        run_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Autonomous vision-action loop for the computer_use step type.

        Unlike agent_instruction (which burns orchestration LLM tokens on every
        micro-decision), this handler owns the loop itself:

          screenshot → configured vision model decides → sidecar executes → repeat

        The orchestration model is only called when the loop escalates.
        """
        goal = (config.get("goal") or step_data.get("instruction") or "").strip()
        if not goal:
            return {"output": "No goal provided for computer_use step.", "passed": False}

        max_iter = min(int(config.get("max_iterations", 25)), 50)
        stuck_threshold = int(config.get("stuck_threshold", 3))
        escalate = bool(config.get("escalate_on_ambiguity", True))
        resize_w = int(config.get("screenshot_resize_width", 1280))

        iteration_log: List[Dict[str, Any]] = []
        consecutive_stuck = 0
        repeated_action_result_count = 0
        previous_action_result_fingerprint = ""
        chat_id = config.get("_chat_id")
        turn_id = config.get("_turn_id")
        execution_id = f"run:{run_id}" if run_id is not None else f"chat:{chat_id}/turn:{turn_id}"

        logger.info("ComputerUse[%s]: starting — goal=%r max_iter=%d", execution_id, goal[:80], max_iter)

        from distr.core.agent.tools.input.computer_use_live import (
            consume_steering_instructions,
            mark_computer_use_active,
        )

        mark_computer_use_active(execution_id, True)
        try:
            return self._run_computer_use_inner(
                step_data=step_data,
                config=config,
                run_id=run_id,
                goal=goal,
                max_iter=max_iter,
                stuck_threshold=stuck_threshold,
                escalate=escalate,
                resize_w=resize_w,
                iteration_log=iteration_log,
                consecutive_stuck=consecutive_stuck,
                repeated_action_result_count=repeated_action_result_count,
                previous_action_result_fingerprint=previous_action_result_fingerprint,
                chat_id=chat_id,
                turn_id=turn_id,
                execution_id=execution_id,
                consume_steering=consume_steering_instructions,
            )
        finally:
            mark_computer_use_active(execution_id, False)

    def _run_computer_use_inner(
        self,
        *,
        step_data: Dict[str, Any],
        config: dict,
        run_id: Optional[int],
        goal: str,
        max_iter: int,
        stuck_threshold: int,
        escalate: bool,
        resize_w: int,
        iteration_log: List[Dict[str, Any]],
        consecutive_stuck: int,
        repeated_action_result_count: int,
        previous_action_result_fingerprint: str,
        chat_id: Any,
        turn_id: Any,
        execution_id: str,
        consume_steering,
    ) -> Dict[str, Any]:
        active_goal = goal

        # Optional zero-LLM instant desktop command short-circuit (<2 ms) after first cancellation check
        if config.get("enable_instant_commands"):
            if _se()._computer_use_cancelled(run_id=run_id, chat_id=chat_id, turn_id=turn_id):
                return {
                    "output": self._cu_format_summary(
                        goal,
                        iteration_log,
                        "Cancelled before the next computer-use action.",
                    ),
                    "passed": False,
                }
            instant_outcome = self._cu_try_instant_goal(goal, config)
            if instant_outcome is not None:
                return instant_outcome

        for i in range(max_iter):
            if _se()._computer_use_cancelled(run_id=run_id, chat_id=chat_id, turn_id=turn_id):
                return {
                    "output": self._cu_format_summary(
                        goal,
                        iteration_log,
                        "Cancelled before the next computer-use action.",
                    ),
                    "passed": False,
                }

            # Drain any live mid-run voice/chat steering instructions.
            steering_notes = consume_steering()
            if steering_notes:
                joined = "; ".join(steering_notes)
                active_goal = f"{active_goal}\nLive user update: {joined}"
                iteration_log.append({"i": i + 1, "type": "user_steering", "description": joined, "result": "applied"})

            # ── 1. Capture + resize screenshot ──────────────────────────────
            screenshot_b64 = self._cu_capture_screenshot(resize_w)
            if not screenshot_b64:
                return {"output": "Failed to capture screenshot — is the sidecar running?", "passed": False}

            # ── 2. Ask vision model what to do next ─────────────────────────
            action = self._cu_decide_action(active_goal, screenshot_b64, iteration_log, i)

            action_type = action.get("type", "unknown")
            logger.info("ComputerUse[%s]: iter %d action=%s desc=%r",
                        execution_id, i + 1, action_type, action.get("description", "")[:60])

            if _se()._computer_use_cancelled(run_id=run_id, chat_id=chat_id, turn_id=turn_id):
                return {
                    "output": self._cu_format_summary(
                        goal,
                        iteration_log,
                        "Cancelled before executing the next computer-use action.",
                    ),
                    "passed": False,
                }

            action_event_id = None
            if chat_id:
                try:
                    from distr.core.agent.tool_audit import record_tool_start

                    action_event_id = record_tool_start(
                        int(chat_id),
                        f"computer_use_step__{action_type}",
                        instruction_hint=(
                            f"Computer use step {i + 1}: "
                            f"{action.get('description') or action.get('reason') or action_type}"
                        ),
                        routing_path="computer_use",
                        metadata={"iteration": i + 1, "action_type": action_type},
                    )
                except Exception:
                    logger.debug("ComputerUse: could not record action start", exc_info=True)

            # ── 3. Check terminal states ─────────────────────────────────────
            if action_type == "finished":
                post_ok, post_msg = self._cu_run_post_check(config)
                if not post_ok:
                    iteration_log.append({
                        "i": i + 1,
                        "type": "post_check_failed",
                        "description": post_msg,
                    })
                    if action_event_id:
                        from distr.core.chat_turns import finish_tool

                        finish_tool(action_event_id, success=False, summary=post_msg, detail=post_msg)
                    consecutive_stuck += 1
                    if consecutive_stuck >= stuck_threshold:
                        summary = self._cu_format_summary(goal, iteration_log, f"Post-check failed: {post_msg}")
                        return {"output": summary, "passed": False, "post_check_error": post_msg}
                    continue
                summary = self._cu_format_summary(
                    goal,
                    iteration_log,
                    f"{action.get('reason', 'Goal achieved.')} ({post_msg})" if post_msg else action.get("reason", "Goal achieved."),
                )
                if action_event_id:
                    from distr.core.chat_turns import finish_tool

                    finish_tool(action_event_id, success=True, summary=action.get("reason", "Goal achieved."), detail=summary)
                return {"output": summary, "passed": True}

            if action_type == "stuck":
                consecutive_stuck += 1
                iteration_log.append({"i": i + 1, "type": "stuck", "description": action.get("reason", "")})
                if action_event_id:
                    from distr.core.chat_turns import finish_tool

                    finish_tool(
                        action_event_id,
                        success=False,
                        summary=action.get("reason", "Computer use is stuck."),
                        detail=action.get("reason", "Computer use is stuck."),
                    )
                if consecutive_stuck >= stuck_threshold:
                    if escalate:
                        escalation = self._cu_escalate(goal, screenshot_b64, iteration_log, step_data, run_id)
                        if escalation:
                            return escalation
                    return {
                        "output": self._cu_format_summary(
                            goal, iteration_log,
                            f"Stuck after {i + 1} iterations: {action.get('reason', '')}",
                        ),
                        "passed": False,
                    }
                continue
            else:
                consecutive_stuck = 0

            # ── 4. Execute the action via sidecar ────────────────────────────
            exec_result = self._cu_execute_action(action)
            iteration_log.append({
                "i": i + 1,
                "type": action_type,
                "description": action.get("description", ""),
                "result": exec_result[:200],
            })
            if action_event_id:
                from distr.core.agent.tool_audit import classify_tool_result_status
                from distr.core.chat_turns import finish_tool

                action_status = classify_tool_result_status(exec_result)
                finish_tool(
                    action_event_id,
                    success=action_status not in {"failed", "error", "cancelled"},
                    summary=exec_result[:1200],
                    detail=exec_result,
                )

            cosmetic_action_fields = {
                "description",
                "reason",
                "summary",
                "thought",
                "rationale",
                "explanation",
            }
            executable_action = {
                key: value
                for key, value in action.items()
                if key not in cosmetic_action_fields
            }
            action_result_fingerprint = json.dumps(
                {"action": executable_action, "result": exec_result},
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            )
            if action_result_fingerprint == previous_action_result_fingerprint:
                repeated_action_result_count += 1
            else:
                previous_action_result_fingerprint = action_result_fingerprint
                repeated_action_result_count = 1
            if repeated_action_result_count >= stuck_threshold:
                return {
                    "output": self._cu_format_summary(
                        goal,
                        iteration_log,
                        (
                            "Stopped after the same action and result repeated "
                            f"{repeated_action_result_count} times without progress."
                        ),
                    ),
                    "passed": False,
                }

            import time as _time
            _time.sleep(0.4)  # Let the UI settle before next screenshot

        return {
            "output": self._cu_format_summary(
                goal, iteration_log,
                f"Reached max iterations ({max_iter}) without completing goal.",
            ),
            "passed": False,
        }

    @staticmethod
    def _cu_run_post_check(config: Dict[str, Any]) -> tuple[bool, str]:
        """Run a deterministic post-check before accepting a vision 'finished' claim."""
        post_check = config.get("post_check")
        if not isinstance(post_check, dict) or not post_check:
            if config.get("require_post_check"):
                return False, "post_check required but not configured"
            return True, ""

        check_type = str(post_check.get("type") or "").strip().lower()
        try:
            if check_type == "file_exists":
                target = Path(str(post_check.get("path") or "")).expanduser()
                if target.exists():
                    return True, f"verified file exists: {target.name}"
                return False, f"expected file not found: {target}"
            if check_type == "http_status":
                import urllib.request

                url = str(post_check.get("url") or "").strip()
                expected = int(post_check.get("expected_status", 200))
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=float(post_check.get("timeout", 5.0))) as resp:
                    code = int(getattr(resp, "status", 0) or 0)
                if code == expected:
                    return True, f"verified HTTP {code} from {url}"
                return False, f"expected HTTP {expected} from {url}, got {code}"
            if check_type == "command":
                cmd = post_check.get("cmd")
                args = cmd if isinstance(cmd, list) else str(cmd or "").split()
                if not args:
                    return False, "post_check command is empty"
                proc = subprocess.run(
                    args,
                    cwd=str(post_check.get("cwd")) if post_check.get("cwd") else None,
                    capture_output=True,
                    text=True,
                    timeout=float(post_check.get("timeout", 15.0)),
                    check=False,
                )
                if proc.returncode == 0:
                    return True, f"verified command exited 0: {' '.join(args[:4])}"
                return False, f"post_check command exited {proc.returncode}"
            if check_type == "git_dirty":
                from distr.core.receipts import capture_git_snapshot

                snap = capture_git_snapshot(str(post_check.get("repo_path") or ""))
                if snap.get("is_git_repo") and int(snap.get("dirty_count") or 0) > 0:
                    return True, f"verified git dirty ({snap['dirty_count']} files)"
                return False, "expected dirty git working tree, none found"
            return False, f"unknown post_check type: {check_type!r}"
        except Exception as exc:
            return False, f"post_check {check_type!r} failed closed: {exc}"

    def _cu_capture_screenshot(
        self,
        max_width: int = 1280,
        *,
        private_window_rects: Optional[List[List[int]]] = None,
    ) -> Optional[str]:
        """Capture the screen and return a base64 JPEG resized to max_width (with optional app-scoped window masking)."""
        try:
            from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
            result = call_sidecar_tool("capture_screen", {}, timeout=15)
            raw_b64 = result.get("data", "")
            if not raw_b64:
                return None

            import base64, io
            from PIL import Image
            raw = base64.b64decode(raw_b64)
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            if private_window_rects is not None:
                from distr.core.capture.privacy_guard import FrameGuard, mask_frame_to_rects

                img = mask_frame_to_rects(img, private_window_rects)
            w, h = img.size
            if w > max_width:
                scale = max_width / w
                img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=80)
            jpeg_bytes = buf.getvalue()
            if private_window_rects is not None:
                scaled_rects = private_window_rects
                if w > max_width:
                    s = max_width / w
                    scaled_rects = [
                        [int(r[0] * s), int(r[1] * s), max(1, int(r[2] * s)), max(1, int(r[3] * s))]
                        for r in private_window_rects
                        if len(r) == 4
                    ]
                guard = FrameGuard(scaled_rects, size=img.size)
                if not guard.check_jpeg(jpeg_bytes):
                    logger.error("ComputerUse: FrameGuard blocked frame (%s)", guard.tripped)
                    return None
            return base64.b64encode(jpeg_bytes).decode()
        except Exception as exc:
            logger.error("ComputerUse: screenshot failed: %s", exc)
            return None

    def _cu_try_instant_goal(self, goal: str, config: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Attempt <2 ms zero-LLM instant command dispatch gated by SafetyGate."""
        from distr.core.instant_commands import InstantError, default_instant_tracker
        from distr.core.safety import SafetyGate, parse_command_line

        mode = str(config.get("mode") or "background")
        pointer = config.get("pointer")
        ptr_tuple = (int(pointer[0]), int(pointer[1])) if isinstance(pointer, (list, tuple)) and len(pointer) == 2 else None
        try:
            matched = default_instant_tracker.match_and_plan(
                goal,
                width=int(config.get("frame_width", 1440)),
                height=int(config.get("frame_height", 900)),
                pointer=ptr_tuple,
                app=config.get("target_app"),
            )
        except InstantError:
            return None
        if matched is None:
            return None

        _intent, lines = matched
        return self.execute_streamed_computer_use_plan(
            [line + "\n" for line in lines],
            mode=mode,  # type: ignore[arg-type]
            element_table=config.get("element_table"),
            target_pid=config.get("target_pid"),
        )

    def execute_streamed_computer_use_plan(
        self,
        stream_chunks,
        *,
        mode: str = "background",
        coordinate_space: str = "pixels",
        frame_width: int = 1440,
        frame_height: int = 900,
        element_table=None,
        target_pid: Optional[int] = None,
        killswitch=None,
        on_target_preview=None,
        sidecar_caller=None,
    ) -> Dict[str, Any]:
        """Dispatch streamed command lines as each newline arrives, guarded by StreamGuard, SafetyGate, and KillSwitch."""
        from distr.core.action_clock import ActionTiming, SessionClock
        from distr.core.safety import EscTwiceKillSwitch, LineParser, SafetyGate, moves_focus
        from distr.core.turn_runtime.stream_guard import StreamGuard

        if sidecar_caller is None:
            from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool

            sidecar_caller = call_sidecar_tool

        clock = SessionClock()
        guard = StreamGuard()
        parser = LineParser(
            coordinate_space=coordinate_space,
            frame_width=frame_width,
            frame_height=frame_height,
        )
        gate = SafetyGate(mode=mode)  # type: ignore[arg-type]
        ks = killswitch or EscTwiceKillSwitch()
        timings: List[Dict[str, Any]] = []
        executed: List[str] = []
        focused_el = None
        req_t = clock.now()

        def _dispatch_one(cmd, idx: int) -> tuple[bool, str]:
            nonlocal focused_el
            if ks.tripped:
                for rel in ks.held.drain_release_commands():
                    executed.append(f"released:{rel.raw}")
                return False, f"Aborted by killswitch: {ks.tripped_reason}"

            timing = ActionTiming(turn=1, index=idx, command=cmd.raw, frame_t=0.0, request_t=req_t, headers_t=req_t)
            timing.line_start_t = clock.now()
            timing.line_done_t = timing.line_start_t

            target_el = element_table.get(cmd.element_id) if (element_table is not None and cmd.element_id) else None

            # Parallel target preview feedback before safety gate finishes
            if callable(on_target_preview):
                if target_el is not None:
                    on_target_preview(
                        int(target_el["x"]) + int(target_el["w"]) // 2,
                        int(target_el["y"]) + int(target_el["h"]) // 2,
                        cmd.raw,
                    )
                elif "x" in cmd.args and "y" in cmd.args:
                    on_target_preview(int(cmd.args["x"]), int(cmd.args["y"]), cmd.raw)

            verdict = gate.evaluate_sync(
                cmd,
                target_element=target_el,
                focused_element=focused_el,
                held_modifiers=ks.held.any_held,
            )
            if verdict.decision == "deny":
                timing.dispatched_t = clock.now()
                timings.append(timing.to_dict())
                return False, f"Blocked by safety gate ({verdict.reason}): {cmd.raw}"
            if verdict.decision == "confirm":
                timing.dispatched_t = clock.now()
                timings.append(timing.to_dict())
                return False, f"Confirmation required ({verdict.reason}): {cmd.raw}"

            ks.held.record(cmd)
            if moves_focus(cmd):
                focused_el = target_el

            if mode == "dry-run" or mode == "guide":
                executed.append(f"{mode}:{cmd.raw}")
            elif cmd.verb in ("el_press", "el_focus", "el_type"):
                op = "press" if cmd.verb == "el_press" else ("focus" if cmd.verb == "el_focus" else "type")
                payload: Dict[str, Any] = {"op": op, "n": cmd.element_id}
                if element_table is not None:
                    payload["table_id"] = element_table.table_id
                if target_pid:
                    payload["pid"] = target_pid
                if cmd.verb == "el_type":
                    payload["text"] = cmd.args.get("text", "")
                sidecar_caller("act_element_background", payload, timeout=10)
                executed.append(cmd.raw)
            elif cmd.verb == "scroll":
                direction = "down" if int(cmd.args.get("dy", 0)) >= 0 else "up"
                sidecar_caller(
                    "scroll",
                    {"x": cmd.args["x"], "y": cmd.args["y"], "direction": direction, "amount": 3},
                    timeout=10,
                )
                executed.append(cmd.raw)
            elif cmd.verb in ("click", "double"):
                act = "double_click" if cmd.verb == "double" else (
                    "right_click" if cmd.args.get("button") == "right" else "click"
                )
                sidecar_caller("click_at", {"x": cmd.args["x"], "y": cmd.args["y"], "action": act}, timeout=10)
                executed.append(cmd.raw)
            elif cmd.verb == "press":
                sidecar_caller("press_keys", {"keys": ",".join(cmd.args.get("keys", ()))}, timeout=10)
                executed.append(cmd.raw)
            elif cmd.verb == "type":
                sidecar_caller("type_clipboard", {"text": cmd.args.get("text", "")}, timeout=10)
                executed.append(cmd.raw)
            elif cmd.verb == "open":
                sidecar_caller("launch_app", {"executable": cmd.args.get("text", "")}, timeout=15)
                executed.append(cmd.raw)
            else:
                executed.append(cmd.raw)

            timing.dispatched_t = clock.now()
            timings.append(timing.to_dict())
            return True, ""

        cmd_idx = 0
        for chunk in stream_chunks:
            safe_text = guard.feed(chunk)
            if guard.diverged is not None:
                return {
                    "passed": False,
                    "output": f"Stream diverged mid-turn: {guard.diverged}",
                    "executed": executed,
                    "action_timings": timings,
                }
            for cmd in parser.feed(safe_text):
                cmd_idx += 1
                ok, err_msg = _dispatch_one(cmd, cmd_idx)
                if not ok:
                    return {
                        "passed": False,
                        "output": err_msg,
                        "executed": executed,
                        "action_timings": timings,
                    }

        for cmd in parser.finish():
            cmd_idx += 1
            ok, err_msg = _dispatch_one(cmd, cmd_idx)
            if not ok:
                return {
                    "passed": False,
                    "output": err_msg,
                    "executed": executed,
                    "action_timings": timings,
                }

        return {
            "passed": True,
            "output": f"Executed {len(executed)} streamed command(s).",
            "executed": executed,
            "action_timings": timings,
        }

    def _cu_decide_action(
        self,
        goal: str,
        screenshot_b64: str,
        iteration_log: List[Dict[str, Any]],
        iteration: int,
    ) -> Dict[str, Any]:
        """Ask the vision model to decide the next action. Returns a dict."""
        history = "\n".join(
            f"  {e['i']}. {e['type']}: {e.get('description', '')} → {e.get('result', '')[:80]}"
            for e in iteration_log[-6:]  # last 6 entries to stay within context
        ) or "  (none yet)"

        prompt = self._CU_DECIDE_PROMPT.format(
            goal=goal, n=iteration, history=history,
        )

        try:
            from distr.core.settings import load_settings_from_db
            from distr.core.llm_factory import resolve_computer_use_config
            from distr.core.agent.tools.vision.vision_api import resolve_vision_llm_config
            from distr.core.agent.tools.vision.screenshot_analyzer import ScreenshotAnalyzerTool

            settings = load_settings_from_db()
            configured_provider, configured_model = resolve_computer_use_config(settings)
            fallback_provider, fallback_model = resolve_vision_llm_config(settings)
            provider = configured_provider or fallback_provider
            model = configured_model or fallback_model
            if not provider or not model:
                return {
                    "type": "stuck",
                    "reason": "No Computer Use or vision provider/model is configured.",
                }

            logger.info(
                "ComputerUse: deciding action with configured model %s/%s",
                provider,
                model,
            )
            analyzer = ScreenshotAnalyzerTool()
            content = analyzer._call_vision_api(
                provider.strip().lower(),
                model,
                [screenshot_b64],
                prompt,
                True,
                image_mimes=["image/jpeg"],
            )
            if content.startswith("Error:") and configured_provider and (
                fallback_provider.strip().lower(), fallback_model
            ) != (configured_provider.strip().lower(), configured_model):
                logger.warning(
                    "ComputerUse: configured model failed, falling back to vision %s/%s: %s",
                    fallback_provider,
                    fallback_model,
                    content[:180],
                )
                content = analyzer._call_vision_api(
                    fallback_provider.strip().lower(),
                    fallback_model,
                    [screenshot_b64],
                    prompt,
                    True,
                    image_mimes=["image/jpeg"],
                )
            if content.startswith("Error:"):
                return {"type": "stuck", "reason": content}
            content = content.strip()

            # Extract JSON from response (model may wrap it in markdown)
            m = re.search(r'\{.*\}', content, re.DOTALL)
            if m:
                return json.loads(m.group())
            return {"type": "stuck", "reason": f"Vision model returned non-JSON: {content[:200]}"}
        except Exception as exc:
            logger.error("ComputerUse: vision decision failed: %s", exc)
            return {"type": "stuck", "reason": f"Vision API error: {exc}"}

    def _cu_execute_action(self, action: Dict[str, Any]) -> str:
        """Execute a single computer-use action via the sidecar HTTP API."""
        try:
            from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
            from distr.core.agent.tools.input.window_ops import format_window_list, resolve_window_pid

            action_type = action.get("type", "")

            if action_type == "list_windows":
                result = call_sidecar_tool("list_windows", {}, timeout=15)
                return format_window_list(result.get("windows") or [])

            elif action_type == "focus":
                pid, window = resolve_window_pid(
                    action.get("pid"),
                    action.get("process_name") or "",
                    action.get("title") or "",
                    action.get("app_name") or "",
                )
                result = call_sidecar_tool("focus_window", {"pid": pid}, timeout=10)
                label = window.get("process_name") or window.get("title") or pid
                return f"Focused pid={pid} ({label}): {result.get('success', False)}"

            elif action_type == "launch":
                executable = (action.get("executable") or action.get("app_name") or "").strip()
                if not executable:
                    return "Launch failed: executable is required"
                result = call_sidecar_tool("launch_app", {"executable": executable}, timeout=15)
                return f"Launched {executable}: {result.get('success', False)}"

            elif action_type == "set_bounds":
                pid, window = resolve_window_pid(
                    action.get("pid"),
                    action.get("process_name") or "",
                    action.get("title") or "",
                    action.get("app_name") or "",
                )
                params: Dict[str, Any] = {"pid": pid}
                snap = (action.get("snap") or "").strip().lower()
                if snap:
                    params["snap"] = snap
                else:
                    params["x"] = int(action.get("x") or 0)
                    params["y"] = int(action.get("y") or 0)
                    params["w"] = int(action.get("w") or 0)
                    params["h"] = int(action.get("h") or 0)
                result = call_sidecar_tool("set_window_bounds", params, timeout=10)
                label = window.get("process_name") or window.get("title") or pid
                return (
                    f"Moved {label} pid={pid} to "
                    f"({result.get('x')},{result.get('y')} {result.get('w')}x{result.get('h')}): "
                    f"{result.get('success', False)}"
                )

            elif action_type == "wait":
                wait_params: Dict[str, Any] = {
                    "timeout": int(action.get("timeout") or 10000),
                    "interval": int(action.get("interval") or 500),
                }
                if action.get("name"):
                    wait_params["name"] = action["name"]
                if action.get("control_type"):
                    wait_params["control_type"] = action["control_type"]
                if action.get("app_name"):
                    wait_params["app_name"] = action["app_name"]
                result = call_sidecar_tool(
                    "wait_for_element",
                    wait_params,
                    timeout=int(wait_params["timeout"] / 1000) + 5,
                )
                if result.get("found"):
                    return f"Found {result.get('match_count', 0)} element(s) matching {action.get('name')!r}"
                return f"Element not found: {action.get('name')!r}"

            elif action_type in ("click", "double_click", "right_click"):
                nx = float(action.get("norm_x", 0.5))
                ny = float(action.get("norm_y", 0.5))
                result = call_sidecar_tool("click_at", {
                    "norm_x": nx,
                    "norm_y": ny,
                    "action": action_type,
                }, timeout=10)
                return f"{action_type} at ({nx:.2f}, {ny:.2f}): {result.get('success', False)}"

            elif action_type == "drag":
                fx = float(action.get("from_norm_x", action.get("from_x", 0.5)))
                fy = float(action.get("from_norm_y", action.get("from_y", 0.5)))
                tx = float(action.get("to_norm_x", action.get("to_x", 0.5)))
                ty = float(action.get("to_norm_y", action.get("to_y", 0.5)))
                result = call_sidecar_tool("drag_to", {
                    "from_norm_x": fx,
                    "from_norm_y": fy,
                    "to_norm_x": tx,
                    "to_norm_y": ty,
                }, timeout=15)
                return f"Dragged ({fx:.2f},{fy:.2f}) -> ({tx:.2f},{ty:.2f}): {result.get('success', False)}"

            elif action_type == "annotate":
                from distr.core.agent.tools.input.computer_use_live import get_annotation_bus
                try:
                    from distr.gui.screen_overlay import ensure_screen_overlay
                    ensure_screen_overlay()
                except Exception:
                    pass
                entry = get_annotation_bus().add_annotation(
                    kind=str(action.get("kind") or "label"),
                    text=str(action.get("text") or ""),
                    norm_x=action.get("norm_x", 0.5),
                    norm_y=action.get("norm_y", 0.5),
                    norm_w=action.get("norm_w", 0.15),
                    norm_h=action.get("norm_h", 0.08),
                    to_x=action.get("to_norm_x", action.get("to_x")),
                    to_y=action.get("to_norm_y", action.get("to_y")),
                    color=str(action.get("color") or "cyan"),
                    font_size=int(action.get("font_size") or 16),
                    items=action.get("items"),
                    annotation_id=action.get("annotation_id"),
                )
                return f"Annotated screen ({entry['kind']} id={entry['id']}): {entry['text'][:60]}"

            elif action_type == "clear_annotations":
                from distr.core.agent.tools.input.computer_use_live import get_annotation_bus

                removed = get_annotation_bus().clear_annotations(action.get("annotation_id"))
                return f"Cleared {removed} screen annotation(s)."

            elif action_type == "batch":
                sub_actions = action.get("actions") or []
                if not isinstance(sub_actions, list) or not sub_actions:
                    return "Batch failed: no actions provided"
                outcomes: List[str] = []
                for sub in sub_actions[:6]:
                    if not isinstance(sub, dict) or sub.get("type") in ("batch", "finished", "stuck"):
                        continue
                    res_str = self._cu_execute_action(sub)
                    outcomes.append(res_str)
                    if res_str.startswith(("Execution error:", "Unknown action")):
                        break
                return f"Batch ({len(outcomes)}/{min(len(sub_actions), 6)}): " + " | ".join(outcomes)

            elif action_type == "type":
                result = call_sidecar_tool("type_clipboard", {
                    "text": action.get("text", ""),
                }, timeout=15)
                return f"Typed {len(action.get('text',''))} chars: {result.get('success', False)}"

            elif action_type == "keys":
                result = call_sidecar_tool("press_keys", {
                    "keys": action.get("keys", ""),
                }, timeout=10)
                return f"Pressed {action.get('keys')}: {result.get('success', False)}"

            elif action_type == "scroll":
                params = {
                    "direction": action.get("direction", "down"),
                    "amount": int(action.get("amount", 3)),
                }
                if "norm_x" in action:
                    params["norm_x"] = action["norm_x"]
                    params["norm_y"] = action.get("norm_y", 0.5)
                result = call_sidecar_tool("scroll", params, timeout=10)
                return f"Scrolled {action.get('direction')}: {result.get('success', False)}"

            else:
                return f"Unknown action type: {action_type}"
        except Exception as exc:
            logger.error("ComputerUse: action execution failed: %s", exc)
            return f"Execution error: {exc}"

    def _cu_escalate(
        self,
        goal: str,
        screenshot_b64: str,
        iteration_log: List[Dict[str, Any]],
        step_data: Dict[str, Any],
        run_id: Optional[int],
    ) -> Optional[Dict[str, Any]]:
        """Escalate to the orchestration LLM when the vision loop is stuck.

        Builds a rich prompt summarising what has been tried and asks the main
        model for guidance or a corrective action, then re-enters the loop.
        """
        logger.info("ComputerUse[%s]: escalating to orchestration model", run_id)
        history_text = "\n".join(
            f"  {e['i']}. {e['type']}: {e.get('description', '')} → {e.get('result', '')[:120]}"
            for e in iteration_log
        )
        escalation_instruction = (
            f"A computer-use automation step is stuck trying to achieve this goal:\n"
            f"  {goal}\n\n"
            f"Actions taken so far:\n{history_text}\n\n"
            f"Look at the current screen state and tell me: what should happen next? "
            f"Either provide a specific action instruction or explain what is blocking progress."
        )
        try:
            from distr.core.workflow_agent import WorkflowAgent
            import concurrent.futures
            agent = WorkflowAgent()

            def _run():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                try:
                    return loop.run_until_complete(agent.execute(escalation_instruction))
                finally:
                    loop.close()
                    agent.shutdown()

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                guidance = pool.submit(_run).result(timeout=120)

            if guidance:
                iteration_log.append({"i": "ESC", "type": "escalation", "description": guidance[:300]})
                # Don't return yet — let the caller decide based on guidance content
                logger.info("ComputerUse: orchestration guidance: %s", guidance[:200])
        except Exception as exc:
            logger.error("ComputerUse: escalation failed: %s", exc)

        return None  # Caller will handle the stuck return

    @staticmethod
    def _cu_format_summary(goal: str, iteration_log: List[Dict[str, Any]], final_status: str) -> str:
        """Format a human-readable run summary for the step result."""
        lines = [f"Goal: {goal}", f"Status: {final_status}", "", "Steps taken:"]
        for e in iteration_log:
            desc = e.get("description", "")
            result = e.get("result", "")
            lines.append(f"  {e['i']}. [{e['type']}] {desc}" + (f" → {result}" if result else ""))
        return "\n".join(lines)

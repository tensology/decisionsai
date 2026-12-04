"""ActionStepMixin methods for StepExecutorMixin."""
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


class ActionStepMixin:
    def _run_code(self, step_data: Dict[str, Any], config: dict,
                   run_id: Optional[int] = None) -> Dict[str, Any]:
        """Execute Python code. Generate from instruction if no code provided."""
        return self._run_code_type(step_data, config, "execute_code", run_id=run_id)

    def _run_playwright(self, step_data: Dict[str, Any], config: dict,
                        run_id: Optional[int] = None) -> Dict[str, Any]:
        """Execute Playwright browser automation code."""
        return self._run_code_type(step_data, config, "playwright", run_id=run_id)

    def _run_browser_use(self, step_data: Dict[str, Any], config: dict,
                         run_id: Optional[int] = None) -> Dict[str, Any]:
        """Execute a Browser Use step through the deterministic browser adapter.

        Browser Use remains the explicit workflow action/tool identity while its
        local execution adapter uses Playwright. This keeps runs deterministic
        and usable without requiring a separately configured agentic-browser LLM.
        """
        result = self._run_code_type(step_data, config, "playwright", run_id=run_id)
        output = str(result.get("output") or "")
        result["output"] = (
            "Browser Use executed via the local Playwright adapter."
            + ("\n" + output if output else "")
        )
        result["browser_surface"] = "browser_use"
        result["browser_adapter"] = "playwright"
        return result

    def _run_ytdlp(self, config: dict, run_id: Optional[int] = None) -> Dict[str, Any]:
        """Fetch YouTube/video metadata, subtitles, or search via yt-dlp."""
        from distr.core.yt_dlp_support import run_ytdlp_step

        return run_ytdlp_step(config)

    def _run_code_type(self, step_data: Dict[str, Any], config: dict,
                       action_type: str, run_id: Optional[int] = None) -> Dict[str, Any]:
        """Shared logic for execute_code and playwright steps."""
        exec_code = (config.get("code") or step_data.get("code") or "").strip()
        # Regenerate if stored code is JavaScript (wrong language for the Python runner).
        if exec_code and ("require(" in exec_code or "const {" in exec_code or "const " in exec_code[:80]):
            logger.warning("_run_code_type: stored code appears to be JavaScript, regenerating for step %s", step_data.get("id"))
            exec_code = ""
        if not exec_code and step_data["instruction"].strip():
            exec_code = self._generate_code(step_data["instruction"], action_type, run_id=run_id)
            if exec_code is None:
                return {"output": f"Code generation failed for {action_type}", "passed": False}
        if not exec_code:
            return {"output": "No code or instruction provided", "passed": False}
        try:
            from distr.core.workflow_engine.test_loop import TestLoopService
            svc = TestLoopService()
            # Resolve project working directory if step has a linked project
            cwd = None
            linked_project_id = step_data.get("linked_project_id")
            if not linked_project_id and step_data.get("workflow_id"):
                with _se().get_session() as db:
                    step_obj = db.query(AutoWorkflowStep).filter(
                        AutoWorkflowStep.id == step_data["id"]).first()
                    if step_obj and step_obj.linked_project_id:
                        linked_project_id = step_obj.linked_project_id
            if linked_project_id:
                try:
                    from distr.core.db.projects import Project
                    with _se().get_session() as db:
                        proj = db.query(Project).filter(Project.id == linked_project_id).first()
                        if proj and proj.folder_location:
                            cwd = proj.folder_location
                except Exception:
                    pass
            if action_type == "playwright":
                timeout_seconds = max(1, int(config.get("timeout_seconds", 120) or 120))
                exec_result = svc._execute_playwright(
                    exec_code,
                    headless=config.get("headless", True),
                    timeout=timeout_seconds,
                )
            else:
                timeout_seconds = max(1, int(config.get("timeout_seconds", 60) or 60))
                exec_result = svc._execute_python(
                    exec_code,
                    timeout=timeout_seconds,
                    cwd=cwd,
                )
            stdout = getattr(exec_result, "stdout", "") or (exec_result.get("stdout", "") if isinstance(exec_result, dict) else "")
            stderr = getattr(exec_result, "stderr", "") or (exec_result.get("stderr", "") if isinstance(exec_result, dict) else "")
            exit_code = getattr(exec_result, "exit_code", None)
            if exit_code is None:
                exit_code = exec_result.get("exit_code", 1) if isinstance(exec_result, dict) else 1
            return {"output": (stdout + "\n" + stderr).strip()[:2000], "passed": exit_code == 0}
        except Exception as e:
            return {"output": f"{action_type} execution error: {e}", "passed": False}

    def _run_command(self, config: dict, run_id: Optional[int] = None) -> Dict[str, Any]:
        """Execute a shell command."""
        import subprocess

        from distr.core.rtk_support import run_shell_command
        from distr.core.workflow.blueprint_adherence import format_tool_failure

        cmd = config.get("command", "")
        cwd = config.get("working_directory") or self._project_cwd_for_run(run_id)
        timeout = config.get("timeout_seconds", 60)
        from distr.core.workflow.planning import looks_like_prose_command

        if looks_like_prose_command(str(cmd)):
            # Older plans stored the English instruction as the command
            # (runs 143/147/148). Never hand prose to /bin/sh.
            return {
                "output": format_tool_failure(
                    tool_id="shell",
                    error=f"Step command is a plain-English instruction, not a shell command: {str(cmd)[:160]}",
                    suggestion="Change this step to an agent instruction, or set config.command to a real command.",
                ),
                "passed": False,
            }
        try:
            proc = run_shell_command(cmd, timeout=timeout, cwd=cwd)
            output = (proc.stdout + proc.stderr).strip()[:2000]
            if proc.returncode != 0:
                output = format_tool_failure(
                    tool_id="shell",
                    error=output or f"exit {proc.returncode}",
                    suggestion=f"Retry `{cmd}` once with a narrower scope, or inspect cwd `{cwd or '.'}`.",
                )
            return {"output": output, "passed": proc.returncode == 0}
        except subprocess.TimeoutExpired:
            return {
                "output": format_tool_failure(
                    tool_id="shell",
                    error=f"Command timed out after {timeout}s",
                    suggestion="Shorten the command or raise timeout_seconds once.",
                ),
                "passed": False,
            }
        except Exception as e:
            return {
                "output": format_tool_failure(tool_id="shell", error=str(e)),
                "passed": False,
            }

    def _run_http(self, config: dict, run_id: Optional[int] = None) -> Dict[str, Any]:
        """Make an HTTP request."""
        from distr.core.workflow.blueprint_adherence import format_tool_failure

        url = config.get("url", "")
        method = config.get("method", "GET")
        headers = config.get("headers", {})
        body = config.get("body")
        timeout = config.get("timeout_seconds", 30)
        # Auto-serialize dict bodies as JSON
        json_body = None
        if isinstance(body, dict):
            json_body = body
            body = None
            headers = dict(headers) if headers else {}
            headers.setdefault("Content-Type", "application/json")
        try:
            import requests
            resp = requests.request(method, url, headers=headers, data=body, json=json_body, timeout=timeout)
            output = f"HTTP {resp.status_code}\n{resp.text[:1500]}"
            passed = 200 <= resp.status_code < 400
            if not passed:
                output = format_tool_failure(
                    tool_id="http",
                    error=output,
                    suggestion="Check credentials/URL, or ask for human input if auth is missing.",
                )
            return {"output": output, "passed": passed}
        except Exception as e:
            return {
                "output": format_tool_failure(tool_id="http", error=str(e)),
                "passed": False,
            }

    def _run_recording(self, step_data: Dict[str, Any], config: dict, run_id: Optional[int] = None) -> Dict[str, Any]:
        """Play a recorded action. Async — completes via signal callback.

        Connects to action_playback_finished, action_playback_stopped, AND
        playback_failed (for file-not-found / startup errors) to ensure the
        workflow always advances. Includes a timeout watchdog as a safety net.
        """
        recording_name = self._resolve_recording_name(step_data, config)
        if not recording_name:
            return {"output": "No recording attached to this step", "passed": False}
        try:
            from distr.core.signals import signal_manager
            step_id = step_data["id"]
            # Use the run_id passed from the dispatcher rather than a fragile DB lookup.
            # If run_id is None (isolated step), we still record the result but skip routing.
            _run_id = run_id
            # Fallback: try to look up run_id from DB if not provided (backward compat)
            if _run_id is None:
                with _se().get_session() as db:
                    step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
                    if step:
                        run = db.query(AutoWorkflowRun).filter(
                            AutoWorkflowRun.workflow_id == step.workflow_id,
                            AutoWorkflowRun.current_step_id == step_id,
                            AutoWorkflowRun.status == "running",
                        ).first()
                        if run:
                            _run_id = run.id
            if _run_id is None:
                logger.warning("_run_recording: run_id is None for step %s — workflow routing will be skipped", step_id)
            _done = [False]
            _timeout_seconds = config.get("timeout_seconds", 300)

            def _cleanup():
                """Disconnect all signal handlers."""
                for sig, handler in _handlers:
                    try:
                        sig.disconnect(handler)
                    except Exception:
                        pass

            def _on_playback_done(result_text: str, passed: bool):
                if _done[0]:
                    return
                _done[0] = True
                _cleanup()
                action_id = config.get("action_id") or config.get("recording_id") or step_data.get("action_id")
                if action_id:
                    self._emit_decisions_action_event(
                        step_data,
                        _run_id,
                        "decisions_action_completed",
                        "completed" if passed else "failed",
                        result_text,
                        {
                            "action_id": action_id,
                            "mode": "recording",
                            "recording_filename": recording_name,
                        },
                    )
                self._record_result_and_route(step_id, run_id=_run_id,
                                               result_text=result_text, passed=passed)

            def _on_finished():
                _on_playback_done("Recording completed.", True)

            def _on_stopped(reason: str):
                # "stopped" usually indicates an interruption/cancel path rather
                # than a successful recording completion.
                _on_playback_done(
                    f"Recording stopped: {reason}" if reason else "Recording stopped.",
                    False,
                )

            def _on_failed(error_msg: str):
                _on_playback_done(f"Recording failed: {error_msg}", False)

            # Register handlers on both signal_manager (global) and the
            # ActionPlaybackService instance (for file-not-found errors)
            signal_manager.action_playback_finished.connect(_on_finished)
            signal_manager.action_playback_stopped.connect(_on_stopped)
            _handlers = [
                (signal_manager.action_playback_finished, _on_finished),
                (signal_manager.action_playback_stopped, _on_stopped),
            ]

            # Connect to the playback service's playback_failed signal for
            # early errors (file not found, startup failure) that don't
            # emit action_playback_stopped.
            try:
                svc = getattr(signal_manager, 'action_playback_service', None)
                if svc is not None:
                    svc.playback_failed.connect(_on_failed)
                    _handlers.append((svc.playback_failed, _on_failed))
            except Exception:
                pass  # Playback service not available — skip

            # Timeout watchdog — ensure the workflow can't hang forever
            def _timeout_watchdog():
                import time
                time.sleep(_timeout_seconds)
                if not _done[0]:
                    logger.warning("Recording playback timed out for step %s after %ds",
                                   step_id, _timeout_seconds)
                    _cleanup()
                    self._record_result_and_route(
                        step_id, run_id=_run_id,
                        result_text=f"Recording playback timed out after {_timeout_seconds}s",
                        passed=False)

            watchdog = threading.Thread(target=_timeout_watchdog, daemon=True)
            watchdog.start()

            signal_manager.play_recording_file.emit(recording_name)
            return {"async": True, "message": "Playing recording."}
        except Exception as e:
            return {"output": f"Recording playback error: {e}", "passed": False}

    def _run_decisions_action(self, step_data: Dict[str, Any], config: dict, run_id: Optional[int] = None) -> Dict[str, Any]:
        """Run a saved Decisions Action as a workflow step.

        Recorded actions replay through the desktop playback service. Instruction
        actions are executed through the workflow agent with the saved instruction
        text, keeping both kinds reusable in orchestrator-driven workflows.
        """
        action_id = config.get("action_id") or config.get("recording_id") or step_data.get("action_id")
        if not action_id:
            return {"output": "No Decisions Action selected for this step", "passed": False}
        try:
            if "approved_action" in step_data:
                action = step_data["approved_action"]
            else:
                from distr.core.db import Action

                with _se().get_session() as db:
                    row = db.query(Action).filter(Action.id == int(action_id)).first()
                    action = ({"id": row.id, "title": row.title, "is_instruction": row.is_instruction,
                               "instruction_text": row.instruction_text, "recording_filename": row.recording_filename}
                              if row else None)
            if not action or action["id"] != int(action_id):
                return {"output": f"Decisions Action #{action_id} was not found", "passed": False}
            title = action["title"] or f"Action #{action_id}"
            is_instruction = bool(action["is_instruction"])
            instruction_text = action["instruction_text"] or ""
            recording_filename = action["recording_filename"] or ""

            self._emit_decisions_action_event(
                step_data,
                run_id,
                "decisions_action_started",
                "running",
                f"Started Decisions Action: {title}",
                {
                    "action_id": int(action_id),
                    "title": title,
                    "mode": "instruction" if is_instruction else "recording",
                    "recording_filename": recording_filename,
                },
            )

            if is_instruction:
                if not instruction_text.strip():
                    return {"output": f"Instruction action '{title}' has no instruction text", "passed": False}
                agent_step = dict(step_data)
                agent_step["instruction"] = (
                    f"Run saved Decisions Action: {title}\n\n"
                    f"{instruction_text.strip()}"
                )
                result = self._run_agent(agent_step, run_id)
                passed = bool(result.get("passed"))
                self._emit_decisions_action_event(
                    step_data,
                    run_id,
                    "decisions_action_completed",
                    "completed" if passed else "failed",
                    f"Instruction action {'completed' if passed else 'failed'}: {title}",
                    {"action_id": int(action_id), "title": title, "mode": "instruction", "result": result.get("output", "")[:2000]},
                )
                return result

            if not recording_filename:
                self._emit_decisions_action_event(
                    step_data,
                    run_id,
                    "decisions_action_completed",
                    "failed",
                    f"Recording action has no recording file: {title}",
                    {"action_id": int(action_id), "title": title, "mode": "recording"},
                )
                return {"output": f"Recorded action '{title}' has no recording file", "passed": False}

            rec_config = dict(config)
            rec_config["recording_id"] = int(action_id)
            rec_config["recording_name"] = recording_filename
            return self._run_recording(step_data, rec_config, run_id=run_id)
        except Exception as exc:
            self._emit_decisions_action_event(
                step_data,
                run_id,
                "decisions_action_completed",
                "failed",
                f"Decisions Action failed: {exc}",
                {"action_id": action_id},
            )
            return {"output": f"Decisions Action error: {exc}", "passed": False}

    def _emit_decisions_action_event(
        self,
        step_data: Dict[str, Any],
        run_id: Optional[int],
        event_type: str,
        status: str,
        summary: str,
        payload: Optional[dict] = None,
    ) -> None:
        try:
            from distr.core.orchestrator import emit_event
            workflow_id = step_data.get("workflow_id")
            ticket_id = board_id = project_id = None
            if run_id:
                with _se().get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                    if run:
                        workflow_id = run.workflow_id
                        ticket_id = run.ticket_id
                        board_id = run.board_id
                        project_id = run.project_id
            emit_event(
                source="workflow",
                event_type=event_type,
                status=status,
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=step_data.get("id"),
                ticket_id=ticket_id,
                board_id=board_id,
                project_id=project_id,
                summary=summary,
                payload=payload or {},
            )
        except Exception:
            logger.debug("Could not emit Decisions Action orchestrator event", exc_info=True)

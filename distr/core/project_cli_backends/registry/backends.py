"""Project CLI backend registry module: backends."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, wait
import json
import logging
import os
import re
import subprocess
import time
from typing import Any, Callable, Optional

from distr.core.project_cli_backends.base import (
    BackendStatus,
    BackendTaskResult,
    EventCallback,
    ProjectCliBackend,
    ProjectTask,
)
from distr.core.project_cli_backends.contracts import BackendCapabilities
from distr.core.project_cli_backends.timing import ollama_model_loaded, resolve_worker_timing

from ._runtime import reg as _reg

logger = logging.getLogger("distr.core.project_cli_backends.registry")

from .proposals import (
    PI_JSONL_STREAM_LIMIT,
    PI_WORKFLOW_REPORT_FINALIZATION_TIMEOUT_SECONDS,
    ProposalValidationError,
    _PROPOSAL_FLAGS,
    _PROPOSAL_MAX_IMAGE_BYTES,
    _PROPOSAL_MAX_IMAGE_PIXELS,
    _PROPOSAL_MAX_INPUT,
    _PROPOSAL_MAX_OUTPUT,
    _PROPOSAL_MAX_TOTAL_IMAGE_BYTES,
    _QUEUED_WORKER_SCOPE_INTERVAL,
    _WorkerScopeChanged,
    _proposal_command,
    _proposal_images,
    _proposal_preflight,
    _send_pi_proposal,
)
from .process_registry import (
    DEFAULT_BACKEND_ID,
    _BACKEND_STATUS_CACHE,
    _BACKEND_STATUS_CACHE_LOCK,
    _BACKEND_STATUS_CACHE_TTL_SECONDS,
    _BACKEND_STATUS_TOTAL_TIMEOUT_SECONDS,
    _ONE_SHOT_PROCESSES,
    _ONE_SHOT_PROCESS_LOCK,
    _abort_oneshot_process,
    _clear_oneshot_process,
    _confirm_spawned_execution,
    _confirm_ticket_execution_started,
    _find_oneshot_key,
    _kill_owned_worker_group,
    _normalize_board_id,
    _oneshot_key,
    _register_oneshot_process,
    _task_execution_id,
    _task_execution_kind,
    abort_backend_process,
    backend_process_registered,
    terminate_backend_process,
)
from .mcp_and_env import (
    DEV_MCP_SERVER_NAME,
    _BoundedCliOutput,
    _CURSOR_DEV_MCP_ENV,
    _claude_dev_mcp_args,
    _codex_dev_mcp_args,
    _compact_cli_output,
    _cursor_api_key,
    _cursor_auth_ready,
    _cursor_dev_mcp_install,
    _cursor_dev_mcp_remove,
    _cursor_mcp_keys,
    _cursor_mcp_recover,
    _cursor_mcp_state_dir,
    _decisions_api_base,
    _dev_mcp_server_spec,
    _dev_tool_env,
    _dev_tools_enabled,
    _emit,
    _enabled_dev_tool_names,
    _first_executable,
    _internal_api_token,
    _missing_required_tools_error,
    _preferred_model_error,
    _toml_str,
    _version_for,
    _workflow_callback_env,
)
from .pi_helpers import (
    _CALLBACK_BLOCKER_RE,
    _READ_ONLY_SNAPSHOT_IGNORES,
    _SANDBOX_RESULT_INSTRUCTION,
    _STATUS_SYNONYMS,
    _StatusMatch,
    _WORKER_RESULT_CONTRACT,
    _check_cli_progress,
    _cli_progress_watch,
    _completion_contract_error,
    _describe_exit,
    _extract_report_status,
    _finalize_pi_workflow_session,
    _git_status_short,
    _pi_message_text,
    _pi_print_command,
    _pi_workflow_report_error,
    _pi_workflow_session_id,
    _strip_sandbox_callback_blockers,
    _workflow_report_error,
    _workspace_state_delta,
    _workspace_state_snapshot,
)

class PiBackend(ProjectCliBackend):
    id = "pi"
    name = "Pi"
    description = "Pi coding agent via RPC. This remains the default project backend."
    supports_rpc = True
    supports_install = False
    setup_instructions = "Install Pi with: npm install -g @earendil-works/pi-coding-agent"
    capabilities = BackendCapabilities(
        persistent_session=True,
        steering=True,
        resume=True,
        tools=True,
        files=True,
        structured_output=True,
        local_execution=True,
    )

    def steer(self, message: str, **context: Any) -> dict[str, Any]:
        from distr.core.pi_rpc import get_rpc_session

        project_id = context.get("project_id")
        # Tracked runs use one-shot workers. The project RPC session
        # belongs to interactive chat and cannot identify that workflow run.
        rpc = get_rpc_session(int(project_id)) if project_id and context.get("run_id") is None else None
        if rpc and rpc.is_alive:
            delivered = bool(rpc.steer(message))
            return {
                "success": delivered,
                "delivered": delivered,
                "method": "pi_rpc",
                "backend_id": self.id,
                "error": "" if delivered else "Pi RPC steer was not accepted",
            }
        return {
            "success": True,
            "delivered": False,
            "method": "queued",
            "backend_id": self.id,
            "error": "No live session; steering remains queued on the workflow run",
        }

    def check_availability(self) -> BackendStatus:
        from distr.core.pi_rpc import PiRpcSession

        path = PiRpcSession.find_pi()
        installed = bool(path)
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message="Pi is installed and ready." if installed else "Pi is not installed.",
            path=path,
            version=_version_for(path),
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=True,
            supports_install=False,
        )

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        from distr.core.pi_rpc import PiRpcSession, get_or_create_rpc_session

        if task.adapter_options.get("proposal_only"):
            return await _reg()._send_pi_proposal(task, on_event)

        pi_path = PiRpcSession.find_pi()
        if not pi_path:
            return BackendTaskResult(False, self.id, "pi", error=self.setup_instructions, session_id=task.audit_id)

        last_error = ""
        # Persistent Pi RPC is intentionally fire-and-forget. It is suitable for
        # an interactive chat/terminal turn, but never for tracked ticket work:
        # those callers need the terminal report and workspace evidence before
        # they can update lifecycle state or learn provider health.
        interactive_rpc = (
            task.origin in {"cli", "desktop", "telegram"}
            and not task.ticket_id
            and not task.adapter_options.get("mutation_expected")
        )
        if interactive_rpc:
            try:
                rpc = await get_or_create_rpc_session(task.project_id, task.folder, board_id=task.board_id)
                if rpc.send_prompt(task.instruction, origin=task.origin):
                    return BackendTaskResult(True, self.id, "pi_rpc", session_id=task.audit_id)
            except Exception as exc:
                # Fall through to one-shot print mode. The caller still gets a clear
                # engine value so later routing/fallback can distinguish the path.
                last_error = str(exc)
            else:
                last_error = "Pi RPC did not accept the prompt."

        provider = str(task.adapter_options.get("model_provider") or "")
        loaded = None
        if task.model and (provider.lower() in {"", "ollama", "local"}):
            loaded = ollama_model_loaded(task.model)
        timing = resolve_worker_timing(
            backend_id=self.id,
            model=task.model or "auto",
            provider=provider,
            complexity=task.ticket_complexity,
            configured_timeout_seconds=task.adapter_options.get("timeout_seconds"),
            model_loaded=loaded,
        )

        started_at = time.monotonic()
        watch = await _reg()._cli_progress_watch(task, started_at)
        stop_report = None
        safety_seconds = watch.limits.hard_seconds if watch else timing.timeout_seconds
        _emit(on_event, {
            "type": "backend_started",
            "backend": self.id,
            "model": task.model or "auto",
            "timeout_seconds": safety_seconds,
            "model_loaded": timing.model_loaded,
            "timing_rationale": timing.rationale,
            "message": f"Pi worker started; safety ceiling {safety_seconds}s",
        })
        output_capture = _BoundedCliOutput(head_limit=4_000, tail_limit=40_000)
        assistant_deltas = _BoundedCliOutput(head_limit=8_000, tail_limit=120_000)
        assistant_messages = _BoundedCliOutput(head_limit=12_000, tail_limit=120_000)
        final_assistant = ""
        model_errors: list[str] = []
        progress_events = 0
        last_progress_at = started_at
        warned_no_progress = False
        timed_out = False
        saw_agent_end = False
        inspection_budget_exceeded = False
        inspection_tool_calls = 0
        raw_inspection_budget = task.adapter_options.get("inspection_budget")
        inspection_budget = raw_inspection_budget if isinstance(raw_inspection_budget, dict) else {}
        try:
            max_inspection_tool_calls = max(0, int(inspection_budget.get("max_tool_calls") or 0))
        except (TypeError, ValueError):
            max_inspection_tool_calls = 0
        inspection_enforcement = str(inspection_budget.get("enforcement") or "hard").strip().lower()
        try:
            hard_max_inspection_tool_calls = max(
                max_inspection_tool_calls,
                int(inspection_budget.get("hard_max_tool_calls") or max_inspection_tool_calls or 0),
            )
        except (TypeError, ValueError):
            hard_max_inspection_tool_calls = max_inspection_tool_calls
        inspection_budget_warned = False
        bounded_automation = (
            task.origin == "development"
            and task.adapter_options.get("bounded_automation") == "email_action_items"
        )
        # Long ticket/thread runs checkpoint before the hard ceiling: stop the
        # tool phase early and ask the same durable session for a progress
        # report, so "continue" resumes instead of starting over empty-handed.
        checkpointable = bool(task.execution_session_id) and bool(
            task.origin in {"workflow", "development"} or task.ticket_id
        ) and not bounded_automation
        checkpoint_reserve = min(150, max(60, int(timing.timeout_seconds * 0.15)))
        tool_phase_limit = (
            min(300, max(1, int(task.adapter_options.get("tool_phase_timeout_seconds") or 300)))
            if bounded_automation
            else max(60, timing.timeout_seconds - checkpoint_reserve)
            if checkpointable
            else timing.timeout_seconds
        )
        tool_phase_expired = False
        process: asyncio.subprocess.Process | None = None
        try:
            command = _reg()._pi_print_command(pi_path, task)
            env = _reg()._enriched_cli_env(_reg()._dev_tool_env(task) if _reg()._dev_tools_enabled(task) else None)
            _reg().apply_project_venv(env, task.folder)
            task.verify_launch_scope()
            process = await _reg().asyncio.create_subprocess_exec(
                *command,
                # ``pi -p`` stalls until stdin EOF if stdin is inherited open.
                stdin=asyncio.subprocess.DEVNULL,
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=task.folder,
                limit=PI_JSONL_STREAM_LIMIT,
                # fix2 (item C): own process group, so a terminal Ctrl-C / SIGINT
                # aimed at DecisionsAI's group no longer kills Pi mid-turn
                # (the historic "exit code -2"). Timeout/cancel paths still
                # signal this process directly.
                start_new_session=True,
            )
            _reg()._register_oneshot_process(
                task.project_id,
                self.id,
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )
            await _reg()._confirm_spawned_execution(task, process, on_event)
            assert process.stdout is not None
            while True:
                elapsed = time.monotonic() - started_at
                stop_report = await _reg()._check_cli_progress(watch, task, process, on_event)
                if stop_report:
                    break
                if watch is None and (bounded_automation or checkpointable) and elapsed >= tool_phase_limit:
                    tool_phase_expired = True
                    process.terminate()
                    break
                if watch is None and elapsed >= timing.timeout_seconds:
                    timed_out = True
                    process.terminate()
                    break
                try:
                    wait_for_output = watch.read_timeout(time.monotonic()) if watch else 10.0
                    raw = await asyncio.wait_for(process.stdout.readline(), timeout=wait_for_output)
                except asyncio.TimeoutError:
                    raw = b""
                    if process.returncode is not None:
                        break
                    idle_seconds = round(time.monotonic() - (watch.last_progress_at if watch else last_progress_at), 1)
                    logger.info(
                        "Pi workflow heartbeat audit_id=%s elapsed=%.1fs idle=%.1fs model=%s",
                        task.audit_id, elapsed, idle_seconds, task.model or "auto",
                    )
                    progress_state = "working" if progress_events else (
                        "loading_model" if timing.model_loaded is False else "awaiting_first_output"
                    )
                    _emit(on_event, {
                        "type": "heartbeat",
                        "backend": self.id,
                        "model": task.model or "auto",
                        "elapsed_seconds": round(elapsed, 1),
                        "seconds_since_progress": idle_seconds,
                        "progress_events": progress_events,
                        "progress_state": progress_state,
                        "timeout_seconds": safety_seconds,
                        "model_loaded": timing.model_loaded,
                        "timing_rationale": timing.rationale,
                        "message": (
                            f"Pi worker: {progress_state.replace('_', ' ')} "
                            f"({int(elapsed)}s; last evidence {int(idle_seconds)}s ago)"
                        ),
                    })
                    warning_after = 300 if timing.model_loaded is not True else 120
                    if idle_seconds >= warning_after and not warned_no_progress:
                        warned_no_progress = True
                        _emit(on_event, {
                            "type": "progress_warning",
                            "backend": self.id,
                            "model": task.model or "auto",
                            "elapsed_seconds": round(elapsed, 1),
                            "seconds_since_progress": idle_seconds,
                            "message": (
                                "No model text or tool event has arrived yet; the run is still "
                                "cancelable and should be rerouted if this continues."
                            ),
                        })
                    continue
                if not raw:
                    if process.returncode is not None:
                        break
                    continue
                decoded = raw.decode(errors="replace").strip()
                if not decoded:
                    continue
                output_capture.append(decoded + "\n")
                try:
                    event = json.loads(decoded)
                except json.JSONDecodeError:
                    event = {
                        "type": "executor_output",
                        "message": decoded[:2000],
                    }
                progress_events += 1
                last_progress_at = time.monotonic()
                if isinstance(event, dict):
                    if watch:
                        watch.observe(event, time.monotonic())
                    event_type = str(event.get("type") or "")
                    if event_type == "tool_execution_start" and max_inspection_tool_calls:
                        inspection_tool_calls += 1
                        if (
                            inspection_enforcement == "soft"
                            and inspection_tool_calls > max_inspection_tool_calls
                            and inspection_tool_calls <= hard_max_inspection_tool_calls
                            and not inspection_budget_warned
                        ):
                            inspection_budget_warned = True
                            _emit(on_event, {
                                "type": "inspection_budget_warning",
                                "backend": self.id,
                                "model": task.model or "auto",
                                "observed_tool_calls": inspection_tool_calls,
                                "max_tool_calls": max_inspection_tool_calls,
                                "hard_max_tool_calls": hard_max_inspection_tool_calls,
                                "message": (
                                    f"Inspection passed its {max_inspection_tool_calls}-call target; "
                                    f"allowing a bounded finish up to {hard_max_inspection_tool_calls} calls."
                                ),
                            })
                        hard_limit = (
                            hard_max_inspection_tool_calls
                            if inspection_enforcement == "soft"
                            else max_inspection_tool_calls
                        )
                        if inspection_tool_calls > hard_limit:
                            inspection_budget_exceeded = True
                            _emit(on_event, {
                                "type": "inspection_budget_exceeded",
                                "backend": self.id,
                                "model": task.model or "auto",
                                "observed_tool_calls": inspection_tool_calls,
                                "max_tool_calls": max_inspection_tool_calls,
                                "hard_max_tool_calls": hard_limit,
                                "message": (
                                    f"Inspection stopped after {inspection_tool_calls} tool calls; "
                                    f"this step's hard ceiling is {hard_limit}."
                                ),
                            })
                            process.terminate()
                            break
                    assistant_event = event.get("assistantMessageEvent")
                    if isinstance(assistant_event, dict) and assistant_event.get("type") == "text_delta":
                        assistant_deltas.append(str(assistant_event.get("delta") or ""))
                    if event_type == "message_end":
                        message = event.get("message")
                        if isinstance(message, dict) and message.get("role") == "assistant":
                            message_text = _pi_message_text(message).strip()
                            if message_text:
                                final_assistant = message_text
                                assistant_messages.append(message_text + "\n\n")
                    error_message = str(event.get("errorMessage") or "").strip()
                    if not error_message and isinstance(event.get("message"), dict):
                        error_message = str(event["message"].get("errorMessage") or "").strip()
                    if error_message:
                        model_errors.append(error_message)
                    _emit(on_event, event)
                    if (
                        bounded_automation
                        and event_type == "tool_execution_end"
                        and hard_max_inspection_tool_calls
                        and inspection_tool_calls >= hard_max_inspection_tool_calls
                    ):
                        # Finish the accepted call before stopping. Its result
                        # stays in the durable session for the report-only turn.
                        inspection_budget_exceeded = True
                        process.terminate()
                        break
                    # In one-shot JSON mode Pi's ``agent_end`` event is the
                    # terminal protocol signal. Some provider/extension
                    # combinations leave the wrapper process alive after that
                    # signal, which previously made a completed workflow sit
                    # silent until the outer 15-minute timeout cancelled it.
                    # Stop consuming after the terminal event; the bounded
                    # assistant report above is already authoritative and is
                    # still checked against the workflow return contract.
                    if event_type == "agent_end":
                        saw_agent_end = True
                        break
            try:
                await asyncio.wait_for(process.wait(), timeout=1.0 if saw_agent_end else 5.0)
            except asyncio.TimeoutError:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        except _WorkerScopeChanged:
            raise
        except asyncio.CancelledError:
            if process and process.returncode is None:
                await _reg()._abort_oneshot_process(process)
            raise
        except Exception as exc:
            model_errors.append(str(exc))
        finally:
            if process is not None:
                _reg()._clear_oneshot_process(
                    task.project_id,
                    self.id,
                    process,
                    board_id=task.board_id,
                    execution_id=_task_execution_id(task),
                    execution_kind=_task_execution_kind(task),
                )

        # Pi can emit a complete workflow report and then add a short epilogue
        # in a second assistant message. Selecting only the final message loses
        # the named handoff fields and Status contract, causing a false failure
        # and unnecessary provider escalation. Preserve the bounded sequence of
        # assistant messages; raw JSON/tool logs remain in execution events.
        output = (
            assistant_messages.render()
            or final_assistant
            or assistant_deltas.render()
        ).strip()
        if stop_report:
            return BackendTaskResult(
                False, self.id, "pi_cli",
                error=f"Run INCOMPLETE ({stop_report['run_status']}).", session_id=task.audit_id,
                diagnostics={"incomplete_report": stop_report},
            )
        returncode = process.returncode if process is not None else 1
        report_error = (
            _reg()._pi_workflow_report_error(
                output,
                expected_outputs=task.adapter_options.get("expected_outputs"),
            )
            if task.origin == "workflow" or bounded_automation
            else ""
        )
        recoverable_terminal_errors = bool(model_errors) and saw_agent_end and all(
            any(marker in str(item or "").lower() for marker in (
                "stream ended without finish_reason",
                "stream closed",
                "unexpected eof",
                "connection reset",
            ))
            for item in model_errors
        )
        finalized_after_guardrail = False
        needs_terminal_report = bool(
            report_error
            or (task.ticket_id and not output)
            or (bounded_automation and (tool_phase_expired or inspection_budget_exceeded))
            or (checkpointable and tool_phase_expired)
        )
        if (
            (task.origin == "workflow" or task.ticket_id or bounded_automation or checkpointable)
            and task.execution_session_id
            and needs_terminal_report
            and not timed_out
            and (
                inspection_budget_exceeded
                or tool_phase_expired
                or (
                    saw_agent_end
                    and (not model_errors or recoverable_terminal_errors)
                )
            )
        ):
            finalized_output, finalization_errors = await _reg()._finalize_pi_workflow_session(
                pi_path=pi_path,
                task=task,
                on_event=on_event,
                prior_error=str(report_error or "") or (
                    "The time budget ran out. Report only what is verifiably done, then list what is left "
                    "under Blockers as 'Remaining: ...' so the next run can continue from this session."
                    if checkpointable and tool_phase_expired else ""
                ),
            )
            if finalized_output:
                output = finalized_output
                report_error = _reg()._pi_workflow_report_error(
                    output,
                    expected_outputs=task.adapter_options.get("expected_outputs"),
                )
                if not report_error and (inspection_budget_exceeded or tool_phase_expired):
                    # The guardrail already prevented the extra tool call. A
                    # tool-free terminal report from the same durable session
                    # is the desired bounded recovery, not a reason to discard
                    # all evidence and switch providers.
                    inspection_budget_exceeded = False
                    finalized_after_guardrail = True
            if finalization_errors:
                model_errors.extend(finalization_errors)
        transient_after_report = bool(model_errors) and all(
            any(marker in str(item or "").lower() for marker in (
                "connection error",
                "connection reset",
                "stream closed",
                "stream ended without finish_reason",
                "unexpected eof",
            ))
            for item in model_errors
        )
        ignored_transient_errors = transient_after_report and not report_error
        terminal_event_ok = (
            (saw_agent_end or finalized_after_guardrail)
            and not report_error
            and (not model_errors or ignored_transient_errors)
        )
        if inspection_budget_exceeded:
            error = (
                f"Inspection budget exceeded: model used {inspection_tool_calls} tool calls; "
                f"this step's hard ceiling is {hard_max_inspection_tool_calls if inspection_enforcement == 'soft' else max_inspection_tool_calls}."
            )
        elif timed_out:
            error = (
                f"Pi worker reached its {timing.timeout_seconds}s safety ceiling "
                f"({timing.rationale}); the workflow was stopped cleanly."
            )
        elif checkpointable and tool_phase_expired:
            error = (
                f"Paused near the {timing.timeout_seconds}s time limit and saved its progress. "
                "Say continue to resume from the same session."
            )
        elif model_errors and not ignored_transient_errors:
            error = _preferred_model_error(model_errors)
        elif returncode != 0 and not terminal_event_ok:
            error = _describe_exit("Pi", returncode)
        else:
            error = report_error
        missing_tools_error = _reg()._missing_required_tools_error(task)
        if missing_tools_error:
            error = missing_tools_error
        ok = (
            (returncode == 0 or terminal_event_ok)
            and not timed_out
            and (not model_errors or ignored_transient_errors)
            and not error
        )
        if not output and output_capture.render().strip() and not error:
            error = _reg()._pi_workflow_report_error("") if task.origin == "workflow" else "Pi returned no assistant text."
            ok = False
        _emit(on_event, {
            "type": "backend_finished",
            "backend": self.id,
            "model": task.model or "auto",
            "elapsed_seconds": round(time.monotonic() - started_at, 1),
            "success": ok,
        })
        return BackendTaskResult(
            ok,
            self.id,
            "pi_cli",
            # Preserve both the opening handoff fields and terminal contract.
            # A hard prefix slice silently removed fields placed at the end of
            # otherwise successful local-model responses and caused false
            # validation failures plus pointless retries.
            output=_compact_cli_output(output, limit=12_000),
            error=error or ("" if ok else last_error),
            session_id=task.audit_id,
        )

    def get_messages(self, project_id: int) -> list[dict[str, Any]]:
        from distr.core.pi_rpc import get_rpc_session

        rpc = get_rpc_session(project_id)
        if not rpc:
            return []
        return rpc.get_messages()

    def get_buffer(self, project_id: int, lines: int = 100) -> str:
        from distr.core.pi_rpc import get_rpc_session

        rpc = get_rpc_session(project_id)
        return rpc.get_buffer(lines) if rpc else ""

    async def restart(self, project_id: int, folder: str) -> BackendTaskResult:
        from distr.core.pi_rpc import get_or_create_rpc_session, kill_rpc_session

        await kill_rpc_session(project_id)
        rpc = await get_or_create_rpc_session(project_id, folder)
        return BackendTaskResult(True, self.id, "pi_rpc", output="", error="" if rpc.is_alive else "Pi session did not start.")


class OneShotCliBackend(ProjectCliBackend):
    executable_candidates: list[str] = []
    command_args: list[str] = []
    structured_jsonl = False
    capabilities = BackendCapabilities(
        steering=True,
        tools=True,
        files=True,
        structured_output=True,
    )

    def steer(self, message: str, **context: Any) -> dict[str, Any]:
        return {
            "success": True,
            "delivered": False,
            "method": "queued",
            "backend_id": self.id,
        }

    def check_availability(self) -> BackendStatus:
        path = _reg()._first_executable(self.executable_candidates)
        installed = bool(path)
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message=f"{self.name} is installed and ready." if installed else f"{self.name} command was not found.",
            path=path,
            version=_version_for(path),
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=False,
            supports_install=False,
        )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        return [executable] + self.command_args + [task.instruction]

    def _subprocess_env(self) -> dict[str, str]:
        return _reg()._enriched_cli_env({"TERM": "dumb"})

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        env = self._subprocess_env()
        _reg().apply_project_venv(env, task.folder)
        return env

    def _result_output(self, output: str) -> str:
        """Return the compact result handed to validation and the next step."""
        return _compact_cli_output(output)

    def _terminal_error(self, output: str) -> str:
        return ""

    def _usage_from_output(self, output: str) -> dict[str, Any]:
        """Return normalized usage when a one-shot CLI exposes it."""
        return {}

    def _protocol_events(
        self,
        text: str,
        buffered: str = "",
        *,
        flush: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        """Decode complete JSONL protocol records without exposing transport text."""
        payload = buffered + text
        lines = payload.splitlines(keepends=True)
        remainder = ""
        if lines and not lines[-1].endswith(("\n", "\r")) and not flush:
            remainder = lines.pop()
        events: list[dict[str, Any]] = []
        for line in lines:
            try:
                event = json.loads(line.strip())
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(event, dict):
                events.append(event)
        return events, remainder

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        if task.adapter_options.get("proposal_only"):
            return BackendTaskResult(False, self.id, self.id, error="This backend does not support proposal_only.",
                                     diagnostics={"proposal_error": {"stage": "input_validation", "code": "route_unavailable"}})
        status = self.setup_status()
        if not status.ready or not status.path:
            msg = (status.message or status.setup_instructions or f"{self.name} is not ready.").strip()
            return BackendTaskResult(False, self.id, self.id, error=msg, session_id=task.audit_id)

        _emit(on_event, {"type": "agent_start", "backend": self.id})
        _emit(on_event, {"type": "message_start", "message": {"role": "user", "content": task.instruction}})
        _emit(on_event, {"type": "message_end", "message": {"role": "user", "content": task.instruction}})
        _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "start"}})
        _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "text_start"}})

        cmd = self._build_command(status.path, task)
        _emit(on_event, {
            "type": "command_start",
            "backend": self.id,
            "command": cmd[:-1] + ["<instruction>"],
            "cwd": task.folder,
        })
        started_at = time.monotonic()
        watch = await _reg()._cli_progress_watch(task, started_at)
        stop_report = None
        try:
            env = self._task_subprocess_env(task)
            task.verify_launch_scope()
            process = await _reg().asyncio.create_subprocess_exec(
                *cmd,
                cwd=task.folder,
                # One-shot CLIs get the instruction via argv; never inherit stdin.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            _reg()._register_oneshot_process(
                task.project_id,
                self.id,
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )
            await _reg()._confirm_spawned_execution(task, process, on_event)
        except _WorkerScopeChanged:
            raise
        except Exception as exc:
            msg = f"Failed to start {self.name}: {exc}"
            _emit(on_event, {"type": "error", "message": msg})
            _emit(on_event, {"type": "agent_end", "backend": self.id})
            return BackendTaskResult(False, self.id, self.id, error=msg, session_id=task.audit_id)

        output_buffer = _BoundedCliOutput()
        protocol_buffer = ""
        watch_protocol_buffer = ""
        last_heartbeat_at = started_at
        from distr.core.workflow.run_limits import resolve_run_limits

        try:
            safety_ceiling = max(
                1,
                int((task.adapter_options or {}).get("timeout_seconds") or resolve_run_limits().hard_seconds),
            )
        except (TypeError, ValueError):
            safety_ceiling = resolve_run_limits().hard_seconds
        timed_out = False

        def _emit_liveness_heartbeat() -> None:
            nonlocal last_heartbeat_at
            now = time.monotonic()
            elapsed = round(now - started_at, 1)
            _emit(on_event, {
                "type": "heartbeat",
                "backend": self.id,
                "model": task.model or "auto",
                "elapsed_seconds": elapsed,
                "message": f"{self.name} is still running ({int(elapsed)}s)",
            })
            last_heartbeat_at = now

        try:
            assert process.stdout is not None
            while True:
                stop_report = await _reg()._check_cli_progress(watch, task, process, on_event)
                if stop_report:
                    rc = process.returncode
                    break
                remaining = safety_ceiling - (time.monotonic() - started_at)
                if watch is None and remaining <= 0:
                    timed_out = True
                    process.terminate()
                    break
                try:
                    chunk = await asyncio.wait_for(
                        process.stdout.read(4096),
                        timeout=watch.read_timeout(time.monotonic()) if watch else min(10.0, max(0.1, remaining)),
                    )
                except asyncio.TimeoutError:
                    if watch is None and time.monotonic() - started_at >= safety_ceiling:
                        timed_out = True
                        process.terminate()
                        break
                    _emit_liveness_heartbeat()
                    continue
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                output_buffer.append(text)
                if self.structured_jsonl:
                    if watch:
                        raw_events, watch_protocol_buffer = OneShotCliBackend._protocol_events(
                            self, text, watch_protocol_buffer,
                        )
                        for raw_event in raw_events:
                            watch.observe(raw_event, time.monotonic())
                    protocol_events, protocol_buffer = self._protocol_events(
                        text,
                        protocol_buffer,
                    )
                    for protocol_event in protocol_events:
                        _emit(on_event, protocol_event)
                else:
                    _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": text}})
                # A chatty CLI can continuously produce output, so the read
                # timeout above never fires. Emit a real heartbeat on elapsed
                # time as well; otherwise Mission Control falsely reports a
                # dead worker while it is actively streaming commands.
                if time.monotonic() - last_heartbeat_at >= 10.0:
                    _emit_liveness_heartbeat()
            try:
                rc = await asyncio.wait_for(process.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                process.kill()
                rc = await process.wait()
        except asyncio.CancelledError:
            # Workflow timeouts and user cancellation must stop the underlying
            # provider process too. Without this, the run can be marked failed
            # while Codex/Pi/Claude continues consuming resources in the background.
            await _reg()._abort_oneshot_process(process)
            _emit(on_event, {"type": "error", "message": f"{self.name} execution cancelled."})
            _emit(on_event, {"type": "agent_end", "backend": self.id})
            raise
        except Exception as exc:
            try:
                process.kill()
            except Exception:
                pass
            rc = -1
            output_buffer.append(f"\n{exc}")
        finally:
            _reg()._clear_oneshot_process(
                task.project_id,
                self.id,
                process,
                board_id=task.board_id,
                execution_id=_task_execution_id(task),
                execution_kind=_task_execution_kind(task),
            )

        output = output_buffer.render().strip()
        if stop_report:
            usage = self._usage_from_output(output)
            tokens_in, tokens_out = BackendTaskResult.usage_token_totals(usage)
            return BackendTaskResult(
                False, self.id, self.id,
                error=f"Run INCOMPLETE ({stop_report['run_status']}).", session_id=task.audit_id,
                diagnostics={"incomplete_report": stop_report},
                tokens_in=tokens_in, tokens_out=tokens_out, usage=usage,
            )
        if self.structured_jsonl and protocol_buffer:
            protocol_events, _ = self._protocol_events("", protocol_buffer, flush=True)
            for protocol_event in protocol_events:
                _emit(on_event, protocol_event)
        _emit(on_event, {"type": "message_update", "assistantMessageEvent": {"type": "done"}})
        assistant_message: dict[str, Any] = {"role": "assistant", "content": output}
        usage = self._usage_from_output(output)
        tokens_in, tokens_out = BackendTaskResult.usage_token_totals(usage)
        if usage:
            assistant_message["usage"] = usage
        _emit(on_event, {"type": "message_end", "message": assistant_message})
        _emit(on_event, {"type": "agent_end", "backend": self.id})
        compact_output = self._result_output(output)
        if timed_out:
            error = f"{self.name} reached its {safety_ceiling}s safety ceiling and was stopped."
            return BackendTaskResult(
                False,
                self.id,
                self.id,
                output=compact_output,
                error=error,
                session_id=task.audit_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                usage=usage,
            )
        terminal_error = self._terminal_error(output)
        if rc == 0 and not terminal_error:
            return BackendTaskResult(
                True,
                self.id,
                self.id,
                output=compact_output,
                session_id=task.audit_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                usage=usage,
            )
        return BackendTaskResult(
            False,
            self.id,
            self.id,
            output=compact_output,
            error=terminal_error or compact_output or f"{self.name} exited with code {rc}",
            session_id=task.audit_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            usage=usage,
        )


class CursorBackend(OneShotCliBackend):
    id = "cursor"
    name = "Cursor CLI"
    description = "Cursor's project coding CLI backend."
    executable_candidates = ["cursor-agent"]
    # Account/login auth + live stream so Development UI is not stuck on "Waiting".
    # --force allows shell commands unless explicitly denied. Without it a
    # non-interactive run auto-denies every command, so the agent could only
    # report "Shell was blocked" and never do live work.
    command_args = [
        "--trust",
        "--force",
        "-p",
        "--output-format",
        "stream-json",
        "--stream-partial-output",
    ]
    structured_jsonl = True
    setup_instructions = (
        "Install Cursor CLI support from Cursor, then make sure the cursor-agent command is on PATH."
    )

    def _subprocess_env(self) -> dict[str, str]:
        env = super()._subprocess_env()
        # Prefer account login. Only inject API key when explicitly configured.
        key = _reg()._cursor_api_key()
        if key:
            env["CURSOR_API_KEY"] = key
        return env

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        env = super()._task_subprocess_env(task)
        env.update(_workflow_callback_env(task))
        return env

    def setup_status(self) -> BackendStatus:
        status = super().setup_status()
        status.can_receive_remote_handoff = bool(status.ready)
        status.handoff_method = "one_shot_cli_with_callback"
        status.reporter_path = os.environ.get(
            "DECISIONS_CURSOR_REPORTER",
            os.path.expanduser("~/.cursor/plugins/local/decisions-cursor/scripts/report_decisions_event.py"),
        )
        if status.ready and not _reg()._cursor_auth_ready(status.path):
            status.ready = False
            status.state = "auth_required"
            status.message = (
                "Cursor CLI authentication required. Run: cursor-agent login "
                "(account/subscription auth). API key is optional and not preferred."
            )
            status.setup_required = True
            status.can_receive_remote_handoff = False
        return status

    def _callback_instruction(self, task: ProjectTask) -> str:
        if not task.workflow_id or not task.run_id:
            return ""
        api_base = _decisions_api_base()
        reporter = os.environ.get(
            "DECISIONS_CURSOR_REPORTER",
            os.path.expanduser("~/.cursor/plugins/local/decisions-cursor/scripts/report_decisions_event.py"),
        )
        meta = {
            "api_base": api_base,
            "callback_url_env": "DECISIONS_CALLBACK_URL",
            "workflow_id": task.workflow_id,
            "run_id": task.run_id,
            "step_id": task.step_id,
            "ticket_id": task.ticket_id,
            "project_id": task.project_id,
            "execution_session_id": task.execution_session_id,
            "reporter": reporter,
        }
        return (
            "[DECISIONS CURSOR CALLBACK]\n"
            f"{json.dumps(meta, ensure_ascii=False, separators=(',', ':'))}\n"
            "When this work is opened, prompted, steered, paused, interrupted, blocked, completed, "
            "or materially updated, report the event back to DecisionsAI if DecisionsAI is reachable. "
            "Prefer the reporter script when available:\n"
            f"python3 {json.dumps(reporter)} --callback-url \"$DECISIONS_CALLBACK_URL\" "
            "--event-type cursor_prompt_submitted --status observed --message \"<what the human asked or changed>\"\n"
            "Use event_type values: cursor_started, cursor_prompt_submitted, user_steer, cursor_waiting, "
            "cursor_interrupted, cursor_progress, cursor_completed, cursor_failed, cursor_needs_input.\n"
            "Do not wait until the final answer if the human submits another prompt, changes direction, "
            "or adds constraints mid-run.\n"
            + _WORKER_RESULT_CONTRACT +
            "[/DECISIONS CURSOR CALLBACK]\n\n"
        )

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        installed = _reg()._cursor_dev_mcp_install(task)
        try:
            return await super().send_task(task, on_event)
        finally:
            _reg()._cursor_dev_mcp_remove(installed)

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if os.environ.get(_CURSOR_DEV_MCP_ENV, "").strip().lower() not in {"off", "0", "false"} and _reg()._dev_tools_enabled(task):
            cmd += ["--approve-mcps"]
        if task.model and task.model != "auto":
            cmd += ["--model", task.model]
        return cmd + [self._callback_instruction(task) + task.instruction]

    def _usage_from_output(self, output: str) -> dict[str, Any]:
        """Parse cursor-agent stream-json usage so cost is recorded, not guessed."""
        totals = {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        observed = False
        for line in str(output or "").splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict) or str(event.get("type") or "").lower() != "result":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                message = event.get("message")
                usage = message.get("usage") if isinstance(message, dict) else None
            if not isinstance(usage, dict):
                continue
            observed = True
            for target, source in (
                ("input", "input_tokens"),
                ("output", "output_tokens"),
                ("cacheRead", "cache_read_tokens"),
                ("cacheWrite", "cache_write_tokens"),
            ):
                value = usage.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[target] += int(value)
        if not observed:
            return {}
        totals["totalTokens"] = totals["input"] + totals["output"]
        return totals

    def _protocol_events(
        self,
        text: str,
        buffered: str = "",
        *,
        flush: bool = False,
    ) -> tuple[list[dict[str, Any]], str]:
        """Map Cursor stream-json lines into Decisions turn protocol events."""
        events, remainder = super()._protocol_events(text, buffered, flush=flush)
        mapped: list[dict[str, Any]] = []
        for event in events:
            kind = str(event.get("type") or "").lower()
            subtype = str(event.get("subtype") or "").lower()
            if kind == "assistant":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                content = message.get("content") if isinstance(message, dict) else None
                chunks: list[str] = []
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and str(part.get("type") or "") == "text":
                            piece = str(part.get("text") or "")
                            if piece:
                                chunks.append(piece)
                elif isinstance(content, str) and content:
                    chunks.append(content)
                for piece in chunks:
                    mapped.append(
                        {
                            "type": "message_update",
                            "assistantMessageEvent": {"type": "text_delta", "delta": piece},
                        }
                    )
                continue
            if kind == "thinking":
                thought = str(event.get("text") or "").strip()
                if subtype == "delta" and thought:
                    mapped.append(
                        {
                            "type": "status",
                            "backend": self.id,
                            "message": thought[:240],
                            "summary": "Thinking…",
                        }
                    )
                elif subtype == "completed":
                    mapped.append(
                        {
                            "type": "status",
                            "backend": self.id,
                            "message": "Finished thinking.",
                            "summary": "Thinking complete",
                        }
                    )
                continue
            if kind == "tool_call" or kind.startswith("tool"):
                tool_name = str(
                    event.get("name")
                    or event.get("tool")
                    or (event.get("toolCall") or {}).get("name")
                    or "tool"
                )
                started = subtype in {"", "started", "start", "begin"} or kind.endswith("start")
                mapped.append(
                    {
                        "type": "tool_execution_start" if started else "tool_execution_end",
                        "toolName": tool_name,
                        "toolCallId": str(event.get("id") or event.get("call_id") or tool_name),
                        "summary": f"{tool_name.replace('_', ' ').title()} {'started' if started else 'finished'}.",
                    }
                )
                continue
            if kind == "result":
                result_text = str(event.get("result") or "").strip()
                if result_text and subtype != "error":
                    mapped.append(
                        {
                            "type": "message_update",
                            "assistantMessageEvent": {"type": "text_delta", "delta": result_text},
                        }
                    )
                if subtype == "error" or event.get("is_error"):
                    mapped.append(
                        {
                            "type": "error",
                            "message": result_text or "Cursor CLI reported an error.",
                        }
                    )
                continue
            if kind in {"system", "user"}:
                continue
            mapped.append(event)
        return mapped, remainder

    def _result_output(self, output: str) -> str:
        """Prefer the final result/assistant text from stream-json over raw wire log."""
        text = str(output or "").strip()
        final = ""
        assistants: list[str] = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            kind = str(event.get("type") or "").lower()
            if kind == "result" and not event.get("is_error"):
                piece = str(event.get("result") or "").strip()
                if piece:
                    final = piece
            elif kind == "assistant":
                message = event.get("message") if isinstance(event.get("message"), dict) else {}
                content = message.get("content") if isinstance(message, dict) else None
                if isinstance(content, list):
                    chunks = [
                        str(part.get("text") or "")
                        for part in content
                        if isinstance(part, dict) and str(part.get("type") or "") == "text"
                    ]
                    joined = "".join(chunks).strip()
                    if joined:
                        assistants.append(joined)
                elif isinstance(content, str) and content.strip():
                    assistants.append(content.strip())
        if final:
            return _compact_cli_output(final, limit=12_000)
        if assistants:
            return _compact_cli_output(assistants[-1], limit=12_000)
        return super()._result_output(text)



class IdeHandoffBackend(ProjectCliBackend):
    """Hand work to the Cursor/Codex IDE via a visible work packet and plugin bridge."""

    id = ""
    name = ""
    description = ""
    plugin_label = ""
    setup_instructions = (
        "Install Cursor or VS Code with the DecisionsAI plugin, then make sure the cursor or code command is on PATH."
    )
    capabilities = BackendCapabilities(
        persistent_session=True,
        steering=True,
        resume=True,
        tools=True,
        files=True,
        images=True,
    )

    def steer(self, message: str, **context: Any) -> dict[str, Any]:
        return {
            "success": True,
            "delivered": False,
            "method": "queued",
            "backend_id": self.id,
        }

    def check_availability(self) -> BackendStatus:
        from distr.core.project_cli_backends.ide_handoff import _ide_open_command

        path = _ide_open_command(self.id)
        installed = bool(path)
        requirement = "Codex CLI with app support" if self.id == "codex_ide" else "Cursor or VS Code"
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message=f"{self.name} is ready for IDE handoff." if installed else f"{self.name} requires {requirement} on PATH.",
            path=path,
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=False,
            supports_install=False,
        )

    def setup_status(self) -> BackendStatus:
        status = self.check_availability()
        status.can_receive_remote_handoff = bool(status.ready)
        status.handoff_method = "ide_work_packet"
        status.reporter_path = os.environ.get(
            "DECISIONS_CODEX_REPORTER" if self.id == "codex_ide" else "DECISIONS_CURSOR_REPORTER",
            os.path.expanduser(
                "~/plugins/decisions-codex/scripts/report_decisions_event.py"
                if self.id == "codex_ide"
                else "~/.cursor/plugins/local/decisions-cursor/scripts/report_decisions_event.py"
            ),
        )
        return status

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        if task.adapter_options.get("proposal_only"):
            return BackendTaskResult(False, self.id, self.id, error="This backend does not support proposal_only.",
                                     diagnostics={"proposal_error": {"stage": "input_validation", "code": "route_unavailable"}})
        from distr.core.project_cli_backends.ide_handoff import (
            build_ide_callback_meta,
            open_ide_project,
            start_cursor_harness_agent,
            write_ide_work_packet,
            _reporter_path,
        )

        status = self.check_availability()
        if not status.ready:
            return BackendTaskResult(
                False,
                self.id,
                self.id,
                error=status.message,
                session_id=task.audit_id,
            )

        handoff_event_id = getattr(task, "handoff_event_id", None)
        meta = build_ide_callback_meta(task, backend_id=self.id, handoff_event_id=handoff_event_id)
        loop_summary = ""
        extra = getattr(task, "loop_context_summary", "") or ""
        if extra:
            loop_summary = str(extra)
        task.verify_launch_scope()
        try:
            packet_path = write_ide_work_packet(
                task,
                backend_id=self.id,
                meta=meta,
                loop_context_summary=loop_summary,
            )
        except Exception as exc:
            return BackendTaskResult(
                False,
                self.id,
                self.id,
                error=f"Could not write IDE work packet: {exc}",
                session_id=task.audit_id,
            )

        harness: dict[str, Any] = {}
        if self.id == "cursor_ide":
            harness = start_cursor_harness_agent(task, packet_path)

        opened = open_ide_project(task.folder, packet_path, backend_id=self.id)
        _emit(
            on_event,
            {
                "type": "ide_handoff_dispatched",
                "backend": self.id,
                "work_packet": packet_path,
                "opened": opened,
                "harness_started": bool(harness.get("started")),
            },
        )
        output_lines: list[str] = []
        if self.id == "cursor_ide" and harness.get("started"):
            output_lines.append("Started the Cursor harness on your work packet.")
        elif self.id == "cursor_ide":
            reason = str(harness.get("reason") or "not ready").strip()
            output_lines.append(f"Opened Cursor; harness did not auto-start ({reason}).")
        else:
            output_lines.append(f"Opened {self.name} with your work packet.")
        if opened:
            output_lines.append("Project folder is open in the editor.")
        output_lines.extend(
            [
                f"Packet: {packet_path}",
                "",
                "The harness reports back when this step is done.",
                f"Manual reporter: python3 {json.dumps(_reporter_path(self.id))} "
                '--turn-output "Status: completed\\nSummary: ..."',
            ]
        )
        return BackendTaskResult(
            True,
            self.id,
            self.id,
            output="\n".join(output_lines),
            session_id=task.audit_id,
            waits_for_human=True,
            work_packet_path=packet_path,
        )


class CursorIdeBackend(IdeHandoffBackend):
    id = "cursor_ide"
    name = "Cursor IDE"
    description = "Visible Cursor IDE handoff via DecisionsAI work packet and plugin bridge."
    plugin_label = "Cursor"


class CodexIdeBackend(IdeHandoffBackend):
    id = "codex_ide"
    name = "Codex IDE"
    description = "Visible Codex IDE handoff via DecisionsAI work packet and plugin bridge."
    plugin_label = "Codex"
    setup_instructions = "Install and authenticate Codex CLI, then make sure the codex command is on PATH."


class ClaudeCodeBackend(OneShotCliBackend):
    id = "claude_code"
    name = "Claude Code"
    description = "Anthropic Claude Code CLI backend."
    executable_candidates = ["claude"]
    command_args = ["-p"]
    setup_instructions = "Install Claude Code and authenticate it, then make sure the claude command is on PATH."

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        # --mcp-config/--allowedTools/--add-dir are variadic: keep them before -p.
        dev = _claude_dev_mcp_args(task) if _reg()._dev_tools_enabled(task) else []
        extra_dirs: list[str] = []
        raw_add_dirs = (task.adapter_options or {}).get("add_dirs")
        if isinstance(raw_add_dirs, (list, tuple)):
            for d in raw_add_dirs:
                s = str(d or "").strip()
                if s:
                    extra_dirs += ["--add-dir", s]
        cmd = [executable] + dev + extra_dirs + self.command_args
        if task.model and task.model != "default":
            cmd += ["--model", task.model]
        from distr.core.turn_runtime.anthropic_adapter import FABLE_52_PROGRESS_INSTRUCTION, fable_52_effort, is_fable_52

        if is_fable_52(task.model):
            effort = fable_52_effort(str(task.adapter_options.get("reasoning_effort") or ""))
            cmd += ["--effort", effort, "--append-system-prompt", FABLE_52_PROGRESS_INSTRUCTION]
        return cmd + [task.instruction]

    @staticmethod
    def sanitize_extra_body_for_model(raw_extra_body: str, model: str | None) -> str:
        """Strip Sonnet 5.6-incompatible thinking flags from CLAUDE_CODE_EXTRA_BODY."""
        if not raw_extra_body or not model:
            return raw_extra_body
        ml = str(model).strip().lower()
        if "sonnet-5-6" not in ml and "sonnet-5.6" not in ml and "sonnet 5.6" not in ml:
            return raw_extra_body
        try:
            payload = json.loads(raw_extra_body)
        except Exception:
            return raw_extra_body
        if not isinstance(payload, dict):
            return raw_extra_body
        changed = False
        thinking = payload.get("thinking")
        if isinstance(thinking, dict) and str(thinking.get("type") or "").lower() in {"disabled", "between_tools"}:
            payload.pop("thinking", None)
            changed = True
        elif isinstance(thinking, str) and thinking.lower() in {"disabled", "between_tools"}:
            payload.pop("thinking", None)
            changed = True
        return json.dumps(payload, separators=(",", ":")) if changed else raw_extra_body

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        env = super()._task_subprocess_env(task)
        raw = env.get("CLAUDE_CODE_EXTRA_BODY")
        if raw:
            env["CLAUDE_CODE_EXTRA_BODY"] = self.sanitize_extra_body_for_model(raw, task.model)
        return env


class CodexBackend(OneShotCliBackend):
    id = "codex"
    name = "Codex CLI"
    description = "OpenAI Codex CLI backend for project implementation tasks."
    executable_candidates = ["codex"]
    command_args = ["exec", "--skip-git-repo-check"]
    structured_jsonl = True
    _TRUST_FLAG_CACHE: dict[str, bool] = {}

    @classmethod
    def _supports_trust_flag(cls, executable: str) -> bool:
        """Return True if the installed codex binary supports `codex exec --trust` (0.169.0+)."""
        key = str(executable or "").strip()
        if not key:
            return True
        if key in cls._TRUST_FLAG_CACHE:
            return cls._TRUST_FLAG_CACHE[key]
        if not os.path.isfile(key):
            # Synthetic or unresolvable path (e.g. unit tests) assumes upstream 0.169.0+ CLI.
            return True
        try:
            proc = subprocess.run(
                [key, "exec", "--help"],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            help_text = (proc.stdout or "") + "\n" + (proc.stderr or "")
            supported = "--trust" in help_text
        except Exception:
            supported = False
        cls._TRUST_FLAG_CACHE[key] = supported
        return supported
    setup_instructions = (
        "Install and authenticate Codex CLI, then make sure the codex command is on PATH."
    )

    def _terminal_error(self, output: str) -> str:
        events, _ = self._protocol_events(output, flush=True)
        for event in reversed(events):
            if event.get("type") == "turn.completed":
                return ""
            if event.get("type") != "turn.failed":
                continue
            error = event.get("error")
            if not isinstance(error, dict):
                return "Codex reported a failed turn."
            message = str(error.get("message") or "").strip()
            try:
                payload = json.loads(message)
            except json.JSONDecodeError:
                payload = None
            provider_error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(provider_error, dict):
                error = provider_error
                message = str(error.get("message") or message).strip()
            if error.get("code") == "model_not_found":
                message += " Choose a model available to the signed-in Codex account."
            return _compact_cli_output(message.strip() or "Codex reported a failed turn.")
        return ""

    def setup_status(self) -> BackendStatus:
        status = super().setup_status()
        status.can_receive_remote_handoff = bool(status.ready)
        status.handoff_method = "one_shot_cli_with_callback"
        status.reporter_path = os.environ.get(
            "DECISIONS_CODEX_REPORTER",
            os.path.expanduser("~/plugins/decisions-codex/scripts/report_decisions_event.py"),
        )
        return status

    def _callback_instruction(self, task: ProjectTask) -> str:
        if not task.workflow_id or not task.run_id:
            return ""
        api_base = _decisions_api_base()
        reporter = os.environ.get(
            "DECISIONS_CODEX_REPORTER",
            os.path.expanduser("~/plugins/decisions-codex/scripts/report_decisions_event.py"),
        )
        meta = {
            "api_base": api_base,
            "callback_url_env": "DECISIONS_CALLBACK_URL",
            "workflow_id": task.workflow_id,
            "run_id": task.run_id,
            "step_id": task.step_id,
            "ticket_id": task.ticket_id,
            "project_id": task.project_id,
            "execution_session_id": task.execution_session_id,
            "reporter": reporter,
        }
        return (
            "[DECISIONS CODEX CALLBACK]\n"
            f"{json.dumps(meta, ensure_ascii=False, separators=(',', ':'))}\n"
            "When this work is opened, prompted, steered, paused, interrupted, blocked, completed, "
            "or materially updated, report the event back to DecisionsAI if DecisionsAI is reachable. "
            "Prefer the reporter script when available:\n"
            f"python3 {json.dumps(reporter)} --callback-url \"$DECISIONS_CALLBACK_URL\" "
            "--event-type codex_prompt_submitted --status observed --message \"<what the human asked or changed>\"\n"
            "Use event_type values: codex_started, codex_prompt_submitted, user_steer, codex_waiting, codex_interrupted, "
            "codex_progress, codex_completed, codex_failed, codex_needs_input.\n"
            "Callback reporting is best-effort observability only. DecisionsAI captures the final CLI result directly, so "
            "an unavailable reporter or callback must not block the ticket or be listed under Blockers.\n"
            "Do not wait until the final answer if the human submits another prompt, changes direction, "
            "or adds constraints mid-run.\n"
            + _WORKER_RESULT_CONTRACT +
            "[/DECISIONS CODEX CALLBACK]\n\n"
        )

    def _task_subprocess_env(self, task: ProjectTask) -> dict[str, str]:
        env = super()._task_subprocess_env(task)
        env.update(_workflow_callback_env(task))
        return env

    def _result_output(self, output: str) -> str:
        """Keep Codex's final contract, not its CLI banner/MCP transcript.

        The raw stream is already durable in ProjectExecutionEvent for Mission
        Control. Passing it into validation and the next model wastes context
        and can bury the actual result under startup warnings.
        """
        text = str(output or "").strip()
        assistant_messages: list[str] = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict) or event.get("type") != "item.completed":
                continue
            item = event.get("item")
            if not isinstance(item, dict) or item.get("type") != "agent_message":
                continue
            message = str(item.get("text") or "").strip()
            if message:
                assistant_messages.append(message)
        if assistant_messages:
            return _compact_cli_output(_strip_sandbox_callback_blockers(assistant_messages[-1]), limit=12_000)
        matches = list(re.finditer(r"(?im)^\s*(?:\*\*)?Status(?:\*\*)?\s*:\s*", text))
        if matches:
            return _compact_cli_output(_strip_sandbox_callback_blockers(text[matches[-1].start():]), limit=12_000)
        return super()._result_output(text)

    def _usage_from_output(self, output: str) -> dict[str, Any]:
        """Normalize Codex JSONL usage without guessing at unavailable cost."""
        totals = {
            "input": 0,
            "output": 0,
            "cacheRead": 0,
            "cacheWrite": 0,
            "reasoningOutput": 0,
        }
        observed = False
        for line in str(output or "").splitlines():
            try:
                event = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(event, dict) or event.get("type") != "turn.completed":
                continue
            usage = event.get("usage")
            if not isinstance(usage, dict):
                continue
            observed = True
            for target, source in (
                ("input", "input_tokens"),
                ("output", "output_tokens"),
                ("cacheRead", "cached_input_tokens"),
                ("cacheWrite", "cache_write_input_tokens"),
                ("reasoningOutput", "reasoning_output_tokens"),
            ):
                value = usage.get(source)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    totals[target] += int(value)
        if not observed:
            return {}
        # Codex input_tokens already includes cached input. Keep cache reads as
        # a separate diagnostic and do not double-count them in totalTokens.
        totals["totalTokens"] = totals["input"] + totals["output"]
        return totals

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + list(self.command_args)
        if self._supports_trust_flag(executable) and "--trust" not in cmd:
            cmd.append("--trust")
        cmd.append("--json")
        # Planning and independent-review steps are contracts for observation,
        # not implementation. Enforce that boundary in Codex itself instead of
        # merely detecting writes after the worker has polluted the project.
        # An explicit environment override still controls mutable steps.
        read_only_expected = bool(task.adapter_options.get("read_only_expected"))
        allow_transient_test_writes = bool(
            task.adapter_options.get("allow_transient_test_writes")
        )
        sandbox = (
            "workspace-write"
            if read_only_expected and allow_transient_test_writes
            else "read-only"
            if read_only_expected
            else (os.environ.get("DECISIONSAI_CODEX_SANDBOX") or "workspace-write").strip()
        )
        if sandbox:
            cmd += ["--sandbox", sandbox]
        if task.model and task.model not in ("auto", "default"):
            cmd += ["--model", task.model]
        effort = (task.codex_reasoning_effort or "").strip()
        if effort:
            cmd += ["-c", f'model_reasoning_effort="{effort}"']
        summary = (
            task.codex_reasoning_summary
            or str(task.adapter_options.get("reasoning_summary") or "")
        ).strip().lower()
        if summary in {"auto", "concise", "detailed", "none"}:
            cmd += ["-c", f'model_reasoning_summary="{summary}"']
        tier = (task.codex_service_tier or "").strip()
        if tier:
            cmd += ["-c", f'service_tier="{tier}"']
        if _reg()._dev_tools_enabled(task):
            cmd += _codex_dev_mcp_args(task)
        if sandbox in {"read-only", "workspace-write"}:
            # fix2 (item A): the Codex sandbox blocks loopback networking, so
            # asking the worker to call DecisionsAI only produced false
            # "callback unreachable" blockers. The final message is captured
            # from stdout; tell the worker that instead of widening the sandbox.
            return cmd + [self._callback_instruction(task) + _SANDBOX_RESULT_INSTRUCTION + task.instruction]
        return cmd + [self._callback_instruction(task) + task.instruction]


class HermesAgentBackend(OneShotCliBackend):
    """Optional Nous Hermes Agent CLI (not the Ollama hermes3 model)."""

    id = "hermes_agent"
    name = "Hermes Agent"
    description = "Nous Hermes Agent operator CLI (~/.hermes). Optional; not required for the Orchestrator."
    executable_candidates = ["hermes"]
    command_args = ["chat"]
    setup_instructions = (
        "Install Nous Hermes Agent: NONINTERACTIVE=1 bash scripts/setup_project_clis.sh hermes-agent "
        "then run hermes setup. See docs/nous-hermes-agent.md."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default"):
            cmd += ["--model", task.model]
        return cmd + ["-q", task.instruction]


class OpenCodeBackend(OneShotCliBackend):
    """OpenCode CLI — provider/model via build.nvidia.com, OpenRouter, Kilo, etc."""

    id = "opencode"
    name = "OpenCode"
    description = "OpenCode agent CLI with multi-provider model routing."
    executable_candidates = ["opencode"]
    command_args = ["run"]
    setup_instructions = (
        "Install OpenCode and configure providers with opencode providers login "
        "or NVIDIA_API_KEY / KILO_API_KEY in your shell."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.folder:
            cmd += ["--dir", task.folder]
        if task.model and task.model not in ("auto", "default", ""):
            model = task.model
            provider = str(task.adapter_options.get("model_provider") or "").strip().lower()
            if provider == "kilocode" and not model.startswith("kilo/"):
                model = f"kilo/{model}"
            cmd += ["-m", model]
        return cmd + [task.instruction]

    async def send_task(self, task: ProjectTask, on_event: Optional[EventCallback] = None) -> BackendTaskResult:
        result = await super().send_task(task, on_event=on_event)
        if result.success and task.origin == "workflow":
            report_error = _reg()._workflow_report_error(result.output, self.name)
            if report_error:
                result.success = False
                result.error = report_error
        return result


class ClineBackend(OneShotCliBackend):
    """Cline terminal CLI (shared agent core with the VS Code extension)."""

    id = "cline"
    name = "Cline"
    description = "Cline CLI backend (~/.cline). Uses act mode with yolo for workflow tasks."
    executable_candidates = ["cline"]
    command_args = ["--yolo", "--act"]
    setup_instructions = (
        "Install Cline CLI: NONINTERACTIVE=1 bash scripts/setup_project_clis.sh cline "
        "then run cline auth to configure your model provider."
    )

    def check_availability(self) -> BackendStatus:
        path = _reg()._first_executable(self.executable_candidates)
        installed = bool(path)
        return BackendStatus(
            id=self.id,
            name=self.name,
            installed=installed,
            ready=installed,
            state="ready" if installed else "missing",
            message=f"{self.name} is installed and ready." if installed else f"{self.name} command was not found.",
            path=path,
            version=_version_for(path, ["version"]),
            setup_required=not installed,
            setup_instructions=self.setup_instructions,
            supports_rpc=False,
            supports_install=False,
        )

    def _subprocess_env(self) -> dict[str, str]:
        env = super()._subprocess_env()
        env["FALLOW_AGENT_SOURCE"] = "cline"
        return env

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.folder:
            cmd += ["--cwd", task.folder]
        if task.model and task.model not in ("auto", "default", ""):
            cmd += ["--model", task.model]
        return cmd + [task.instruction]


class AntigravityBackend(OneShotCliBackend):
    """Google Antigravity CLI (agy) headless backend."""

    id = "antigravity"
    name = "Antigravity CLI"
    description = "Google Antigravity CLI (agy) headless backend with stream-json output."
    executable_candidates = ["agy"]
    command_args = ["--output-format", "stream-json"]
    structured_jsonl = True
    setup_instructions = (
        "Install Google Antigravity CLI (agy) and sign in, then make sure the agy command is on PATH."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default", ""):
            cmd += ["--model", task.model]
        return cmd + ["--print", task.instruction]


class WarpAgentBackend(OneShotCliBackend):
    """Warp Oz headless agent CLI backend."""

    id = "warp"
    name = "Warp Agent (Oz)"
    description = "Warp Oz headless coding agent CLI with multi-model routing."
    executable_candidates = ["oz"]
    command_args = ["agent", "run"]
    setup_instructions = (
        "Install Warp's standalone Oz CLI (oz) and authenticate with WARP_API_KEY or oz login."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default", ""):
            cmd += ["--model", task.model]
        return cmd + ["--prompt", task.instruction]


class DeepSeekHarnessBackend(OneShotCliBackend):
    """DeepSeek Harness (@deepseek-ai/dsh) CLI backend."""

    id = "deepseek_harness"
    name = "DeepSeek Harness (dsh)"
    description = "DeepSeek Harness CLI (@deepseek-ai/dsh) with auxiliary model routing."
    executable_candidates = ["dsh"]
    command_args = ["run"]
    setup_instructions = (
        "Install DeepSeek Harness: npm install -g @deepseek-ai/dsh and configure DEEPSEEK_API_KEY."
    )

    def _build_command(self, executable: str, task: ProjectTask) -> list[str]:
        cmd = [executable] + self.command_args
        if task.model and task.model not in ("auto", "default", ""):
            cmd += ["--model", task.model]
        return cmd + [task.instruction]




def __getattr__(name: str):
    return getattr(_reg(), name)

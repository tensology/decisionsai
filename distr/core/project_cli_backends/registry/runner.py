"""Project CLI backend registry module: runner."""
from __future__ import annotations

import asyncio
import json
import os
import logging
import time
from typing import Any, Callable, Optional

from distr.core.project_cli_backends.base import (
    BackendStatus,
    BackendTaskResult,
    EventCallback,
    ProjectCliBackend,
    ProjectTask,
)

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
    _with_internal_token,
)
from .backends import (
    ClaudeCodeBackend,
    ClineBackend,
    CodexBackend,
    CodexIdeBackend,
    CursorBackend,
    CursorIdeBackend,
    HermesAgentBackend,
    IdeHandoffBackend,
    OneShotCliBackend,
    OpenCodeBackend,
    PiBackend,
)

def _execution_event_message(event: dict[str, Any]) -> str:
    if not isinstance(event, dict):
        return ""

    def _structured_message(value: Any) -> str:
        if not isinstance(value, dict):
            return str(value or "")[:1000]
        content = value.get("content")
        if isinstance(content, str):
            return content[:1000]
        if isinstance(content, list):
            text_parts: list[str] = []
            has_reasoning = False
            has_tool = False
            for part in content:
                if not isinstance(part, dict):
                    continue
                part_type = str(part.get("type") or "").lower()
                if part_type in {"thinking", "reasoning", "reasoning_details"}:
                    has_reasoning = True
                    continue
                if part_type in {"toolcall", "tool_call", "tool_use"}:
                    has_tool = True
                    continue
                text_value = part.get("text") or part.get("content")
                if isinstance(text_value, str) and text_value.strip():
                    text_parts.append(text_value.strip())
            if text_parts:
                joined = " ".join(text_parts)
                return joined[:1000] if len(joined) <= 500 else "Worker is processing project context."
            if has_tool:
                return "Worker is using a project tool."
            if has_reasoning:
                return "Worker is reasoning over the ticket and project evidence."
        role = str(value.get("role") or "").lower()
        if role == "assistant":
            return "Worker completed a reasoning turn."
        return "Worker reported a structured execution update."

    message = event.get("message")
    if message:
        return _structured_message(message)
    if event.get("role") or isinstance(event.get("content"), list):
        return _structured_message(event)
    if event.get("type") == "command_start" and event.get("command"):
        command = event.get("command")
        if isinstance(command, list):
            return "Command: " + " ".join(str(part) for part in command)
        return "Command: " + str(command)
    assistant_event = event.get("assistantMessageEvent")
    if isinstance(assistant_event, dict):
        if assistant_event.get("type") == "text_delta":
            delta = str(assistant_event.get("delta") or "").strip()
            lines = delta.splitlines()
            lowered = delta.lower()
            if delta.startswith("exec\n") or (" exited " in lowered and " in " in lowered):
                return "Worker ran a project command."
            if "# decisionsai step handoff" in lowered:
                return "Worker received the ticket and step context."
            has_patch_marker = any(
                line.startswith(("@@", "diff --git", "*** Begin Patch"))
                for line in lines
            )
            changed_lines = sum(
                1 for line in lines
                if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
            )
            if "*** begin patch" in lowered or (has_patch_marker and changed_lines >= 2):
                return "Worker is updating project files."
            if len(delta) > 1000 and ("# " in delta or "---\nname:" in lowered):
                return "Worker loaded project guidance."
            if len(delta) > 500:
                return "Worker is processing project context."
            return delta[:600]
        if assistant_event.get("type"):
            return str(assistant_event.get("type"))[:1000]
    if event.get("type"):
        return str(event.get("type"))[:1000]
    return ""


def _compact_execution_value(value: Any, *, depth: int = 0) -> Any:
    """Bound one CLI event before it reaches any live or durable consumer."""
    if depth >= 5:
        return str(value)[:1000]
    if isinstance(value, dict):
        return {
            str(key): _compact_execution_value(item, depth=depth + 1)
            for key, item in list(value.items())[:40]
            if str(key) not in {"partial", "thinkingSignature"}
        }
    if isinstance(value, (list, tuple)):
        return [_compact_execution_value(item, depth=depth + 1) for item in list(value)[:20]]
    if isinstance(value, str):
        return value[:4000]
    return value



def _live_assistant_text_delta(event: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return a turn-sink copy of a streaming text_delta, or None.

    Development execution records compact and throttle ``message_update``
    events before they reach Mission Control and SQLite. The live
    Development thread still needs the raw delta so cli_harness can emit
    OUTPUT_DELTA mid-turn. Planning proposal mode never uses that wrapper
    and already forwards these events unchanged.
    """
    if not isinstance(event, dict) or str(event.get("type") or "").strip().lower() != "message_update":
        return None
    assistant = event.get("assistantMessageEvent")
    if not isinstance(assistant, dict) or str(assistant.get("type") or "") != "text_delta":
        return None
    delta = str(assistant.get("delta") or "")
    if not delta:
        return None
    live = {
        "type": "message_update",
        "assistantMessageEvent": {"type": "text_delta", "delta": delta},
    }
    session_id = event.get("execution_session_id")
    if session_id is not None:
        live["execution_session_id"] = session_id
    return live


def _compact_execution_event(event: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(event, dict):
        return {"value": str(event)[:4000]}
    if str(event.get("type") or "").strip().lower() == "message_update":
        # Token deltas can split a credential label and its value across
        # different events, making content-aware redaction impossible. The
        # terminal message is persisted on message_end; streaming updates only
        # need a semantic progress marker for Mission Control.
        assistant_event = event.get("assistantMessageEvent")
        update_type = (
            str(assistant_event.get("type") or "")
            if isinstance(assistant_event, dict)
            else ""
        )
        return {
            "type": "message_update",
            "update_type": update_type,
            "summary": _execution_event_message(event),
        }
    compact = _compact_execution_value(event)
    return compact if isinstance(compact, dict) else {"value": str(compact)[:4000]}


def _is_duplicate_progress_event(
    event: dict[str, Any],
    message: str,
    *,
    previous_message: str,
    previous_at: float,
    now: float,
) -> bool:
    """Coalesce bursty CLI deltas before they hit SQLite, WebSocket, and chat.

    Streaming backends often resend the complete assistant message for every
    token.  Comparing only the rendered message misses those growing deltas and
    can create hundreds of database writes and browser updates per second.  A
    human progress surface does not need token cadence, so persist at most one
    changing message per second and suppress an unchanged message for longer.
    Lifecycle, command and tool events are never throttled here.
    """
    if str((event or {}).get("type") or "") != "message_update":
        return False
    elapsed = now - previous_at
    if elapsed < 1.0:
        return True
    return bool(message and message == previous_message and elapsed < 5.0)


def _handoff_callback_metadata(task: ProjectTask) -> dict[str, Any]:
    api_base = _decisions_api_base()
    callback: dict[str, Any] = {"api_base": api_base}
    if task.workflow_id and task.run_id:
        callback.update({
            "continue_url": _with_internal_token(f"{api_base}/api/workflows/{int(task.workflow_id)}/runs/{int(task.run_id)}/continue"),
            "bridge_url": _with_internal_token(f"{api_base}/api/workflows/{int(task.workflow_id)}/runs/{int(task.run_id)}/codex-events"),
        })
    return callback


def _loop_handoff_extra(workflow_id: int | None, run_id: int | None) -> dict[str, Any]:
    """Attach loop contract context to CLI handoff when available."""
    if not run_id:
        return {}
    try:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflow
        from distr.core.workflow.planning import build_loop_context_summary

        with get_session() as db:
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run:
                return {}
            run_data = json.loads(run.run_data or "{}") or {}
            loop_contract = run_data.get("loop_contract") or {}
            if not loop_contract and workflow_id:
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
                if wf and wf.workflow_input:
                    loop_contract = json.loads(wf.workflow_input or "{}") or {}
            if not loop_contract:
                return {}
            iteration = int(run_data.get("loop_iteration") or 0)
            extra: dict[str, Any] = {
                "loop_contract": loop_contract,
                "loop_context_summary": build_loop_context_summary(loop_contract, iteration),
            }
            steering = (run_data.get("run_briefing_steering") or "").strip()
            if steering:
                extra["run_briefing_steering"] = steering
            return extra
    except Exception:
        return {}


def _update_run_handoff_state(
    *,
    run_id: int | None,
    packet: dict[str, Any],
    handoff_event_id: int | None = None,
    state: str = "dispatched",
    result: dict[str, Any] | None = None,
) -> None:
    if not run_id:
        return
    try:
        from distr.core.db import get_session
        from distr.core.workflow.runtime_contract import lock_step_result_run

        with get_session() as db:
            run = lock_step_result_run(db, int(run_id))
            if not run or run.status not in {"running", "waiting"}:
                return
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            completion = run_data.get("early_ide_completion")
            if (state == "waiting_ide" and isinstance(completion, dict)
                    and completion.get("execution_session_id") == packet.get("execution_session_id")):
                return
            handoff = dict(packet or {})
            if handoff_event_id:
                handoff["handoff_event_id"] = int(handoff_event_id)
            handoff["state"] = state
            if result:
                handoff["result"] = result
            history = run_data.get("backend_handoffs") if isinstance(run_data.get("backend_handoffs"), list) else []
            history.append(handoff)
            run_data["backend_handoffs"] = history[-20:]
            run_data["latest_backend_handoff"] = handoff
            run_data["execution_session_id"] = packet.get("execution_session_id") or run_data.get("execution_session_id")
            if state in {"needs_human_input", "human_took_over", "changes_requested"}:
                run_data["human_intervention_state"] = state
            run.run_data = json.dumps(run_data)
            db.commit()
    except Exception:
        pass


async def run_project_task(
    project: Any,
    instruction: str,
    *,
    chat_id: Optional[int] = None,
    audit_id: Optional[int] = None,
    run_id: Optional[int] = None,
    workflow_id: Optional[int] = None,
    step_id: Optional[int] = None,
    on_event: Optional[EventCallback] = None,
    origin: str = "cli",
    ticket_id: Optional[int] = None,
    ticket_complexity: str = "medium",
    backend_id_override: Optional[str] = None,
    model_override: Optional[str] = None,
    codex_reasoning_effort_override: Optional[str] = None,
    codex_service_tier_override: Optional[str] = None,
    board_id_override: Optional[int] = None,
    adapter_options: Optional[dict[str, Any]] = None,
    proactive_candidate_id: Optional[int] = None,
    proactive_scope_error: Optional[Callable[[str, int], str]] = None,
    turn_id: Optional[int] = None,
    cancel_requested: Optional[Callable[[], bool]] = None,
    queued_workflow: bool = False,
) -> BackendTaskResult:
    from distr.core.db.projects import Project
    if isinstance(project, Project) and project.deleted_at is not None:
        return BackendTaskResult(False, "", "project_removed", error="Project has been removed from active work")
    if (adapter_options or {}).get("proposal_only"):
        # This branch precedes snapshots, database execution records, instruction
        # enrichment and normal backend normalization (which defaults unknown IDs
        # to Pi). No project execution context is enriched here. Individual CLIs
        # may still include their own global instructions or skill metadata.
        selected = str(backend_id_override or getattr(project, "coding_backend", "") or "").strip().lower()
        if selected not in {"pi", "codex"}:
            return BackendTaskResult(False, selected, "proposal_rejected",
                                     error="This backend does not support restricted planning proposals.",
                                     diagnostics={"proposal_error": {"stage": "input_validation", "code": "route_unavailable"}})
        task = ProjectTask(project_id=int(project.id), project_name=project.name or "",
                           folder="", instruction=instruction, chat_id=chat_id, audit_id=audit_id,
                           run_id=run_id, workflow_id=workflow_id, step_id=step_id,
                           origin="proposal", ticket_id=ticket_id, board_id=board_id_override,
                           model=str(model_override or ""),
                           adapter_options=dict(adapter_options or {}),
                           required_capabilities=list((adapter_options or {}).get("required_capabilities") or []))
        if selected == "codex":
            from distr.core.project_cli_backends.codex_proposal import send_codex_proposal
            return await send_codex_proposal(task, on_event)
        return await PiBackend().send_task(task, on_event)
    if ticket_id is not None:
        from distr.core.db import get_session
        from distr.core.work_intake.service import ticket_execution_precondition_error
        from distr.core.initiative.pi_write_proposals import execution_freshness_error
        continuation_session_id = (adapter_options or {}).get("_continuation_session_id")
        continuation_owner = None

        def continuation_error(db):
            if continuation_session_id is None:
                return None
            from distr.core.db.kanban import ProjectExecutionSession
            parent = db.get(ProjectExecutionSession, continuation_session_id) if type(continuation_session_id) is int else None
            try:
                packet = json.loads(parent.input_packet or "{}") if parent else {}
            except (TypeError, ValueError):
                packet = {}
            if not isinstance(packet, dict):
                packet = {}
            if (not parent or parent.status != "running" or parent.ticket_id != ticket_id
                    or parent.project_id != int(project.id) or packet.get("chat_id") != chat_id
                    or packet.get("turn_id") != turn_id):
                return "The fallback continuation does not match a live ticket execution."
            return None

        with get_session() as db:
            error = continuation_error(db)
            if error:
                return BackendTaskResult(False, backend_id_override or "", "request_precondition", error=error)
            if continuation_session_id is not None:
                continuation_owner = f"session:{continuation_session_id}"
            error = ticket_execution_precondition_error(db, ticket_id,
                chat_id=chat_id, turn_id=turn_id,
                dispatch_owner=continuation_owner or (f"workflow:{run_id}" if run_id else None))
            if isinstance(error, dict):
                return BackendTaskResult(False, backend_id_override or "", "queued_waiting",
                                         output=error["message"], waits_for_human=True, evidence=error)
        error = error or execution_freshness_error(ticket_id)
        if error:
            return BackendTaskResult(False, backend_id_override or "", "request_precondition", error=error)
    from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
    from distr.core.workflow.pmc_contract import is_pmc_project, ticket_preflight
    if is_pmc_project(getattr(project, "name", ""), getattr(project, "folder_location", "")) and not (adapter_options or {}).get("read_only_expected"):
        try:
            from distr.core.db import get_session
            with get_session() as db:
                pmc_preflight = ticket_preflight(db, ticket_id, project.folder_location)
        except (ValueError, OSError) as exc:
            return BackendTaskResult(False, backend_id_override or "", "pmc_preflight", error=str(exc))
        # Keep the normal ticket entry point, but execute actions through checked tools.
        from distr.core.workflow.pmc_contract import execution_root
        from distr.core.turn_runtime.contracts import ModelRoute, TurnRequest, TurnScope
        from distr.core.turn_runtime.service import execute_turn
        options = dict(adapter_options or {})
        request = TurnRequest(
            instruction=instruction, project=project,
            route=ModelRoute(provider=str(options.get("model_provider") or ""),
                             model=str(model_override or getattr(project, "coding_backend_model", "") or ""),
                             backend_id=backend_id_override or _reg().get_project_backend_id(project),
                             adapter_options=options),
            scope=TurnScope(chat_id=chat_id or 0, project_id=int(project.id), ticket_id=ticket_id,
                            board_id=board_id_override, turn_id=turn_id,
                            project_folder=str(execution_root(project.folder_location, pmc_preflight))),
            complexity=ticket_complexity,
            metadata={"source": "development", "pmc_source_root": project.folder_location,
                      "pmc_preflight": pmc_preflight, "run_id": run_id, "workflow_id": workflow_id,
                      "step_id": step_id, "audit_id": audit_id,
                      "dispatch_owner": f"workflow:{run_id}" if run_id else None},
        )
        try:
            require_plan_prerequisites(ticket_id, project_id=project.id, board_id=board_id_override,
                                       chat_id=chat_id, run_id=run_id)
            result = await execute_turn(request, runtime_id="native",
                                        on_event=(lambda event: on_event(event.to_dict())) if on_event else None)
        except (ValueError, OSError) as exc:
            return BackendTaskResult(False, request.route.backend_id, "pmc_contract", error=str(exc))
        return BackendTaskResult(result.success, result.backend_id, result.runtime_id,
                                 output=result.output, error=result.error,
                                 execution_session_id=result.execution_session_id,
                                 waits_for_human=result.waits_for_human, evidence=result.evidence)
    try:
        require_plan_prerequisites(ticket_id, project_id=project.id, board_id=board_id_override,
                                   chat_id=chat_id, run_id=run_id)
    except PlanPrerequisiteError as exc:
        return BackendTaskResult(False, backend_id_override or '', 'plan_prerequisites', error=str(exc))
    from distr.core.kanban.project_execution import (
        append_execution_event,
        complete_execution_session,
        create_execution_session,
        execution_session_is_cancelled,
    )
    from distr.core.project_cli_backends.live_sessions import any_live_session_running

    board_id = _normalize_board_id(board_id_override)
    if board_id is None and ticket_id:
        try:
            from distr.core.orchestrator import resolve_board_id_for_ticket

            board_id = resolve_board_id_for_ticket(int(ticket_id))
        except Exception:
            board_id = None

    backend_id = _reg().normalize_backend_id(backend_id_override) if backend_id_override else _reg().get_project_backend_id(project)
    backend = _reg().get_backend(backend_id)
    from distr.core.project_cli_backends.ide_handoff import is_ide_backend, plugin_source_for

    ide_mode = is_ide_backend(backend_id)
    route_type = "ide_bridge" if ide_mode else "project_cli"
    route_backend = plugin_source_for(backend_id) if ide_mode else backend_id
    loop_extra = _reg()._loop_handoff_extra(workflow_id, run_id)
    worktree_override = str(
        (adapter_options or {}).get("worktree_path")
        or (adapter_options or {}).get("working_dir_override")
        or ""
    ).strip()
    # Every CLI worker and reviewer belonging to an isolated run uses that run's worktree.
    if not worktree_override and run_id is not None:
        try:
            from distr.core.db import get_session
            from distr.core.db.workflow import AutoWorkflowRun

            with get_session() as _wt_db:
                _wt_run = _wt_db.get(AutoWorkflowRun, int(run_id))
                _wt_data = json.loads(_wt_run.run_data or "{}") if _wt_run is not None else {}
            if isinstance(_wt_data, dict) and _wt_data.get("worktree_isolated") and _wt_data.get("worktree_path"):
                worktree_override = str(_wt_data["worktree_path"])
        except (ValueError, TypeError):
            worktree_override = ""
    if worktree_override and not os.path.isdir(worktree_override):
        return BackendTaskResult(False, backend_id, "worktree_missing",
                                 error=f"Isolated worktree is missing: {worktree_override}. Refusing to run in the shared project folder.")
    effective_folder = worktree_override or (project.folder_location or "")
    task = ProjectTask(
        project_id=int(project.id),
        project_name=project.name or "",
        folder=effective_folder,
        instruction=instruction,
        chat_id=chat_id,
        audit_id=audit_id,
        run_id=run_id,
        workflow_id=workflow_id,
        step_id=step_id,
        origin=origin,
        model=(model_override if model_override is not None else (getattr(project, "coding_backend_model", "") or "")).strip(),
        ticket_id=ticket_id,
        board_id=board_id,
        ticket_complexity=ticket_complexity,
        codex_reasoning_effort=(codex_reasoning_effort_override or "").strip(),
        codex_service_tier=(codex_service_tier_override or "").strip(),
        adapter_options=adapter_options or {},
        required_capabilities=list((adapter_options or {}).get("required_capabilities") or []),
        turn_id=turn_id,
    )
    selected_model = task.model or "auto"
    selection_reason = "explicit backend override" if backend_id_override else "project backend setting"
    if model_override:
        selection_reason += "; explicit model override"
    elif task.model:
        selection_reason += "; project model setting"
    else:
        selection_reason += "; backend default model"
    routed_reason = str((adapter_options or {}).get("route_selection_reason") or "").strip()
    if routed_reason:
        # fix2: record *why* the workflow chose this route (e.g. the inherited
        # thread composer route), not just that it was passed explicitly.
        selection_reason = routed_reason
    if backend_id == "codex" and task.model in ("", "auto", "default") and not task.adapter_options.get("proposal_only"):
        from distr.core.project_cli_backends.catalog_probe import codex_automatic_model_override

        verified_default = await asyncio.to_thread(codex_automatic_model_override, task.folder)
        if verified_default:
            task.model = selected_model = verified_default
            selection_reason += "; Codex account default replaced an unavailable CLI default"
    git_status_before = _reg()._git_status_short(task.folder)
    read_only_expected = bool(task.adapter_options.get("read_only_expected"))
    mutation_expected = bool(task.adapter_options.get("mutation_expected"))
    workspace_contract_enabled = read_only_expected or mutation_expected
    workspace_state_before = (
        _reg()._workspace_state_snapshot(task.folder) if workspace_contract_enabled else {}
    )
    runtime_snapshot: dict[str, Any] = {}
    try:
        from distr.core.terminal import get_project_runtime_snapshot

        runtime_snapshot = get_project_runtime_snapshot(task.project_id)
    except Exception:
        runtime_snapshot = {}

    ticket_title = ""
    if ticket_id:
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanTicket

            with get_session() as db:
                ticket_row = (
                    db.query(KanbanTicket)
                    .filter(KanbanTicket.id == int(ticket_id))
                    .first()
                )
                if ticket_row and ticket_row.title:
                    ticket_title = str(ticket_row.title).strip()
        except Exception:
            ticket_title = ""

    execution_session_id = create_execution_session(
        project_id=task.project_id,
        ticket_id=ticket_id,
        workflow_id=workflow_id,
        run_id=run_id,
        step_id=step_id,
        audit_id=audit_id,
        route_type=route_type,
        route_backend=route_backend,
        selected_model=selected_model,
        selection_reason=selection_reason,
        complexity=ticket_complexity,
        origin=origin,
        input_packet={
            "project_id": task.project_id,
            **({"chat_id": task.chat_id} if task.chat_id is not None else {}),
            **({"turn_id": turn_id} if turn_id is not None else {}),
            "project_name": task.project_name,
            "folder": task.folder,
            **({"worktree_path": effective_folder} if (worktree_override and effective_folder == worktree_override) else {}),
            "ticket_id": ticket_id,
            "ticket_title": ticket_title,
            "workflow_id": workflow_id,
            "board_id": board_id,
            "run_id": run_id,
            "step_id": step_id,
            "audit_id": audit_id,
            "backend_id": backend_id,
            "model": selected_model,
            "model_provider": str(task.adapter_options.get("model_provider") or ""),
            "reasoning_effort": task.codex_reasoning_effort,
            "service_tier": task.codex_service_tier,
            "complexity": ticket_complexity,
            "origin": origin,
            **({"automation_id": task.adapter_options["automation_id"]}
               if task.adapter_options.get("automation_id") else {}),
            **({"proactive_candidate_id": proactive_candidate_id}
               if origin == "proactive_orchestrator" and proactive_candidate_id is not None else {}),
            "instruction": instruction,
            "git_status_before": git_status_before,
            "read_only_expected": read_only_expected,
            "work_mode": task.adapter_options.get("work_mode"),
            "runtime_snapshot": runtime_snapshot,
        },
    )
    task.execution_session_id = execution_session_id
    from distr.core.kanban.canonical_launch import worker_contract_context
    captured_context = worker_contract_context(execution_session_id)
    if captured_context:
        task.canonical_launch = True
        task.instruction = captured_context + "\n\nCurrent execution instruction:\n" + task.instruction

    active_scope_stopped = False

    def verify_queue_scope(*, accepting_result: bool = False, running_worker: bool = False) -> None:
        nonlocal active_scope_stopped
        from distr.core.workflow.dispatcher import _recheck_queued_run_scope

        failure = _recheck_queued_run_scope(
            run_id, claimed_step_id=step_id, accepting_result=accepting_result, running_worker=running_worker,
        )
        if failure:
            active_scope_stopped = running_worker
            reason = "queue_scope_changed"
            message = failure.get("error")
            if failure.get("ignored"):
                if failure.get("status") in ("running", "waiting"):
                    message = "This step is no longer the current queued step."
                    reason = "queue_step_superseded"
                else:
                    message = "The queued run is no longer active."
                    reason = "queue_launch_stopped"
            raise _WorkerScopeChanged(message, reason, queue_outcome=failure)

    if proactive_scope_error is not None or queued_workflow:
        def verify_scope(folder: str) -> None:
            if queued_workflow:
                verify_queue_scope()
            if proactive_scope_error is not None:
                message = proactive_scope_error(folder, execution_session_id)
                if message:
                    raise _WorkerScopeChanged(message, "proactive_scope_changed")

        task.before_launch = verify_scope

    def _normalized_output_packet(raw: Any, **metadata: Any) -> dict[str, Any]:
        from distr.core.project_cli_backends.contracts import normalize_execution_result
        from distr.core.kanban.canonical_packet import result_evidence

        return {
            **normalize_execution_result(
                raw,
                backend_id=backend_id,
                attempt_id=execution_session_id,
            ).to_dict(),
            **result_evidence(raw),
            **metadata,
        }

    def _status_payload(status: Any) -> dict[str, Any]:
        if status is None:
            return {}
        try:
            raw = status.to_dict()
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
        return {
            "id": getattr(status, "id", backend_id),
            "name": getattr(status, "name", getattr(backend, "name", "") or backend_id),
            "ready": bool(getattr(status, "ready", False)),
            "state": getattr(status, "state", "") or "",
            "message": getattr(status, "message", "") or "",
            "setup_required": bool(getattr(status, "setup_required", False)),
            "setup_instructions": getattr(status, "setup_instructions", "") or "",
        }

    setup_status = backend.setup_status()
    preflight_payload = {
        "backend_id": backend_id,
        "backend_name": getattr(backend, "name", "") or backend_id,
        "route_type": route_type,
        "route_backend": route_backend,
        "model": selected_model,
        "project_id": task.project_id,
        "project_name": task.project_name,
        "folder": task.folder,
        "preflight": _status_payload(setup_status),
    }
    if any_live_session_running(int(project.id), exclude_backend_id=backend_id, board_id=board_id):
        msg = "Another workflow CLI is already processing work for this board. Wait for it to finish before starting a different backend."
        append_execution_event(
            execution_session_id,
            "preflight",
            status="failed",
            message=msg,
            payload={**preflight_payload, "reason": "live_session_conflict"},
        )
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet({
                "backend_id": backend_id,
                "engine": backend_id,
                "success": False,
                "error": msg,
            }, preflight=preflight_payload["preflight"]),
            error=msg,
        )
        return BackendTaskResult(
            False,
            backend_id,
            backend_id,
            error=msg,
            execution_session_id=execution_session_id,
        )
    if not setup_status.ready:
        msg = (setup_status.message or setup_status.setup_instructions or f"{backend.name or backend_id} is not ready.").strip()
        append_execution_event(
            execution_session_id,
            "preflight",
            status="failed",
            message=msg,
            payload=preflight_payload,
        )
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet({
                "backend_id": backend_id,
                "engine": backend_id,
                "success": False,
                "error": msg,
            }, preflight=preflight_payload["preflight"]),
            error=msg,
        )
        return BackendTaskResult(
            False,
            backend_id,
            backend_id,
            error=msg,
            execution_session_id=execution_session_id,
        )

    # Backstop for direct prompts and any execution path that did not pass
    # through workflow route selection. This probe never invokes a model or
    # spends tokens. Workflow approvals carry an explicit one-run override.
    provider_financial = None
    if not bool(task.adapter_options.get("provider_preflight_override")):
        try:
            from distr.core.project_cli_backends.provider_preflight import preflight_provider_route
            from distr.core.settings import load_settings_from_db

            provider_financial = preflight_provider_route(
                {
                    "backend": backend_id,
                    "model": selected_model,
                    "model_provider": task.adapter_options.get("model_provider") or "",
                },
                settings=load_settings_from_db(),
                complexity=ticket_complexity,
            )
        except Exception:
            logger.warning("Project CLI provider preflight failed unexpectedly", exc_info=True)
    if provider_financial is not None:
        preflight_payload["provider_financial"] = provider_financial.to_dict()
        # Credit/readiness is informational only; never block dispatch or swap harness.
        if provider_financial.ready is False:
            append_execution_event(
                execution_session_id,
                "provider_preflight",
                status="completed",
                message=(
                    f"{provider_financial.message} Continuing on the configured harness "
                    "(budget/readiness no longer gates dispatch)."
                ),
                payload=preflight_payload,
            )

    append_execution_event(
        execution_session_id,
        "preflight",
        status="completed",
        message=f"{getattr(backend, 'name', '') or backend_id} is ready.",
        payload=preflight_payload,
    )
    setattr(task, "loop_context_summary", str(loop_extra.get("loop_context_summary") or ""))
    setattr(task, "run_briefing_steering", str(loop_extra.get("run_briefing_steering") or ""))
    handoff_packet: dict[str, Any] = {}
    handoff_event_id: int | None = None
    try:
        from distr.core.orchestrator import build_backend_handoff_packet, record_backend_handoff

        handoff_packet = build_backend_handoff_packet(
            backend_id=backend_id,
            model=selected_model,
            instruction=instruction,
            project_id=task.project_id,
            project_name=task.project_name,
            project_folder=task.folder,
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            execution_session_id=execution_session_id,
            route_rationale=selection_reason,
            selection_reason=selection_reason,
            origin=origin,
            complexity=ticket_complexity,
            git_status_before=git_status_before,
            runtime_snapshot=runtime_snapshot,
            callback=_handoff_callback_metadata(task),
            extra=loop_extra,
        )
        guarded = task.before_launch is not None
        handoff_event_id = record_backend_handoff(
            packet=handoff_packet,
            status="prepared" if guarded else "dispatched",
            summary=(f"Prepared work for {backend.name or backend_id}." if guarded
                     else f"Sent work to {backend.name or backend_id}."),
        )
        setattr(task, "handoff_event_id", handoff_event_id)
        _reg()._update_run_handoff_state(
            run_id=run_id,
            packet=handoff_packet,
            handoff_event_id=handoff_event_id,
            state="prepared" if guarded else "dispatched",
        )
    except Exception:
        pass
    if runtime_snapshot:
        try:
            from distr.core.orchestrator import resolve_board_id_for_ticket
            from distr.core.orchestration_events import emit_orchestration_event

            active_count = int(runtime_snapshot.get("active_terminal_count") or 0)
            urls = runtime_snapshot.get("urls") or []
            url_text = ", ".join(str(item.get("url")) for item in urls if isinstance(item, dict) and item.get("url"))
            emit_orchestration_event(
                source="project_runtime",
                event_type="project_runtime_snapshot",
                status="observed",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=step_id,
                ticket_id=ticket_id,
                board_id=board_id or resolve_board_id_for_ticket(ticket_id),
                project_id=task.project_id,
                execution_session_id=execution_session_id,
                summary=(
                    f"Observed {active_count} active project runtime terminal(s)"
                    + (f"; app URL candidates: {url_text}" if url_text else ".")
                ),
                payload=runtime_snapshot,
            )
        except Exception:
            pass
    started = append_execution_event(
        execution_session_id,
        "executor_start",
        status="running",
        message=f"Starting {backend.name or backend_id}.",
        payload={
            "backend_id": backend_id,
            "model": selected_model,
            "runtime_snapshot": runtime_snapshot,
            "backend_handoff": handoff_packet or {},
            "handoff_event_id": handoff_event_id,
        },
    )
    if started is False:
        return BackendTaskResult(False, backend_id, backend_id,
                                 error="Execution stopped before the provider started.",
                                 execution_session_id=execution_session_id)
    try:
        from distr.core.project_cli_backends.live_sessions import mark_live_session_presence, set_live_session_running

        mark_live_session_presence(
            task.project_id,
            backend_id,
            workflow_id=task.workflow_id,
            board_id=task.board_id,
            present=True,
        )
        set_live_session_running(task.project_id, backend_id, True, board_id=task.board_id)
    except Exception:
        pass

    progress_state = {"message": "", "at": 0.0}
    worker_started = False

    def _tracked_event(event: dict[str, Any]) -> None:
        nonlocal worker_started
        if event.get("type") == "execution_started" and event.get("pid"):
            worker_started = True
        if active_scope_stopped:
            return
        from distr.core.orchestrator import redact_handoff_payload

        safe_event = redact_handoff_payload(event)
        if not isinstance(safe_event, dict):
            safe_event = {}
        # Forward text deltas to the turn sink before persistence throttling
        # and compacting, which intentionally drop token text.
        live_delta = _live_assistant_text_delta(safe_event)
        if live_delta:
            live_delta["execution_session_id"] = int(execution_session_id)
            _reg()._emit(on_event, live_delta)
        message = _execution_event_message(safe_event)
        now = time.monotonic()
        if _is_duplicate_progress_event(
            safe_event,
            message,
            previous_message=str(progress_state["message"]),
            previous_at=float(progress_state["at"]),
            now=now,
        ):
            return
        progress_state["message"] = message
        progress_state["at"] = now
        compact_event = _compact_execution_event(safe_event)
        compact_event["execution_session_id"] = int(execution_session_id)
        saved = append_execution_event(
            execution_session_id,
            str((event or {}).get("type") or "event"),
            status="failed" if safe_event.get("type") == "backend_run_incomplete" else "running",
            message=message,
            payload=compact_event,
        )
        if saved is False:
            return
        try:
            from distr.core.project_cli_backends.live_sessions import publish_live_session_event

            publish_live_session_event(task.project_id, backend_id, compact_event, board_id=task.board_id)
        except Exception:
            pass
        _reg()._emit(on_event, compact_event)

    async def run_queued_worker() -> BackendTaskResult:
        worker = asyncio.create_task(backend.send_task(task, on_event=_tracked_event))
        try:
            while not worker.done():
                done, _ = await asyncio.wait((worker,), timeout=_reg()._QUEUED_WORKER_SCOPE_INTERVAL)
                if not done:
                    verify_queue_scope(running_worker=True)
            return worker.result()
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    from distr.core.turn_runtime.contracts import TurnCancelled

    result_returned = False
    try:
        if cancel_requested is not None and cancel_requested():
            raise TurnCancelled("Turn cancelled by the user.")
        if _task_execution_kind(task) == "development_session":
            _reg()._emit(on_event, {
                "type": "executor_start", "message": f"Starting {backend.name or backend_id}.",
                "execution_session_id": execution_session_id,
            })
        task.verify_launch_scope()
        async def send_worker():
            task.verify_launch_scope()
            dispatch_owner = (continuation_owner if ticket_id is not None else None) or (
                f"workflow:{run_id}" if run_id else f"session:{execution_session_id}"
            )
            if ticket_id is not None:
                with get_session() as db:
                    error = ticket_execution_precondition_error(
                        db, ticket_id, claim=True, dispatch_owner=dispatch_owner,
                        chat_id=chat_id, turn_id=turn_id,
                    )
                    error = error or continuation_error(db)
                    error = error or execution_freshness_error(ticket_id)
                    if error:
                        raise ValueError(error)
                    db.commit()
            try:
                from distr.core.keep_awake import keep_awake_lease

                with keep_awake_lease(f"exec-{execution_session_id}"):
                    return await run_queued_worker() if queued_workflow else await backend.send_task(task, on_event=_tracked_event)
            finally:
                if ticket_id is not None and not worker_started and not continuation_owner:
                    from distr.core.work_intake.service import release_ticket_dispatch
                    with get_session() as db:
                        release_ticket_dispatch(db, ticket_id, dispatch_owner)

        if origin == "workflow" and backend_id == "pi":
            from distr.core.project_cli_backends.model_policy import run_with_retired_model_fallback
            from distr.core.settings import load_settings_from_db

            result = await run_with_retired_model_fallback(task, send_worker, settings=load_settings_from_db())
            selected_model = task.model
        else:
            result = await send_worker()
        result_returned = True
        if result is not None and not result.success:
            try:
                from distr.core.project_cli_backends.model_availability import record_model_probe_result

                record_model_probe_result(
                    backend=backend_id,
                    model=selected_model or task.model,
                    provider=str(task.adapter_options.get("model_provider") or ""),
                    transport="cli_harness",
                    error=str(result.error or result.output or ""),
                )
            except Exception:
                logger.debug("Could not record model availability from CLI result", exc_info=True)
        if cancel_requested is not None and cancel_requested():
            raise TurnCancelled("Turn cancelled by the user.")
        if queued_workflow:
            verify_queue_scope(accepting_result=True)
    except _WorkerScopeChanged as exc:
        message = str(exc)
        event_type = "active_scope_changed" if active_scope_stopped else "result_withheld" if result_returned else "preflight"
        append_execution_event(execution_session_id, event_type, status="failed", message=message,
                               payload={"reason": exc.reason})
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet(
                {"success": False, "backend_id": backend_id, "engine": backend_id, "error": message},
                **{exc.reason: True},
            ),
            error=message,
        )
        if handoff_event_id is not None:
            try:
                from distr.core.orchestrator import record_backend_handoff

                record_backend_handoff(
                    packet=handoff_packet, status="failed", event_type="backend_handoff_updated", summary=message,
                )
            except Exception:
                logger.debug("Could not update the stopped handoff", exc_info=True)
        return BackendTaskResult(False, backend_id, backend_id, error=message,
                                 diagnostics={"queue_dispatch_stopped": exc.queue_outcome} if exc.queue_outcome else {},
                                 execution_session_id=execution_session_id)
    except (Exception, asyncio.CancelledError) as exc:
        if isinstance(exc, TurnCancelled) or (cancel_requested is not None and cancel_requested()):
            from distr.core.kanban.project_execution import cancel_execution_session

            cancel_execution_session(execution_session_id)
            if isinstance(exc, TurnCancelled):
                raise
            raise TurnCancelled("Turn cancelled by the user.") from exc
        message = f"{backend.name or backend_id} execution cancelled." if isinstance(exc, asyncio.CancelledError) else str(exc)
        complete_execution_session(
            execution_session_id,
            success=False,
            output_packet=_normalized_output_packet({
                "success": False,
                "backend_id": backend_id,
                "engine": backend_id,
                "error": message,
            }),
            error=message,
        )
        raise
    finally:
        try:
            from distr.core.project_cli_backends.live_sessions import set_live_session_running

            prefix = _oneshot_key(task.project_id, backend_id, task.board_id)[:3]
            with _ONE_SHOT_PROCESS_LOCK:
                sibling_running = active_scope_stopped and any(
                    key[:3] == prefix and process.returncode is None
                    for key, process in _reg()._ONE_SHOT_PROCESSES.items()
                )
            if not sibling_running:
                set_live_session_running(task.project_id, backend_id, False, board_id=task.board_id)
        except Exception:
            pass

    if execution_session_is_cancelled(execution_session_id):
        return BackendTaskResult(False, backend_id, result.engine,
                                 error="Execution stopped before the provider result arrived.",
                                 execution_session_id=execution_session_id)

    # The backend result is returned to the workflow dispatcher and therefore
    # must be redacted as well as the durable execution transcript. A worker
    # may quote a secret it inspected even when it was explicitly told not to.
    from distr.core.orchestrator import redact_handoff_payload

    result.output = str(redact_handoff_payload(result.output or ""))
    result.error = str(redact_handoff_payload(result.error or ""))

    # A successful CLI exit is not proof that its task completed. Apply explicit
    # worker blockers before persisting either the session or Development state.
    task_outcome = _normalized_output_packet(result)
    if task_outcome["status"] in {"blocked", "failed"}:
        result.success = False
        result.waits_for_human = bool(task_outcome["waits_for_human"])
        result.error = task_outcome["error"]

    result.execution_session_id = execution_session_id
    git_status_after = _reg()._git_status_short(task.folder)
    workspace_state_delta = (
        _reg()._workspace_state_delta(
            workspace_state_before,
            _reg()._workspace_state_snapshot(task.folder),
        )
        if workspace_contract_enabled
        else {"changed": False, "added": [], "modified": [], "deleted": [], "total_changed": 0, "truncated": False}
    )
    missing_tools_error = _reg()._missing_required_tools_error(task)
    if missing_tools_error and result.success and not getattr(result, "waits_for_human", False):
        result.success = False
        result.error = missing_tools_error
    if workspace_contract_enabled:
        normalized_result = _normalized_output_packet(result)
        contract_error = _reg()._completion_contract_error(
            result,
            read_only_expected=read_only_expected,
            mutation_expected=mutation_expected,
            workspace_state_delta=workspace_state_delta,
            normalized_result=normalized_result,
            required_tools_error=missing_tools_error,
        )
        if contract_error:
            result.success = False
            result.error = contract_error

    # Expose the normalized evidence on the provider-neutral legacy result so
    # direct-ticket callers apply the exact same completion contract as the
    # durable execution session and workflow dispatcher.
    normalized_result = _normalized_output_packet(result)
    result.artifacts = list(normalized_result.get("artifacts") or [])
    result.evidence = dict(normalized_result.get("evidence") or {})
    result.memory_delta = dict(normalized_result.get("memory_delta") or {})
    result.diagnostics = dict(normalized_result.get("diagnostics") or {})
    result.next_actions = dict(normalized_result.get("next_actions") or {})
    result.workspace_state_delta = dict(workspace_state_delta)
    pending_review = proactive_scope_error is not None
    if getattr(result, "waits_for_human", False) and result.success:
        waiting = append_execution_event(
            execution_session_id,
            "ide_handoff_waiting",
            status="waiting",
            message="Waiting for IDE plugin completion.",
            payload={
                "backend_id": backend_id,
                "work_packet_path": getattr(result, "work_packet_path", "") or "",
                "output": "" if pending_review else (result.output or "")[:4000],
            },
        )
        if pending_review and waiting is False:
            return result
        try:
            from distr.core.orchestrator import record_backend_handoff

            update_packet = {
                **(handoff_packet or {}),
                "git_status_after": git_status_after,
                "work_packet_path": getattr(result, "work_packet_path", "") or "",
            }
            if waiting is not False:
                record_backend_handoff(
                    packet=update_packet,
                    status="waiting",
                    event_type="backend_handoff_updated",
                    summary=f"{backend.name or backend_id} IDE handoff is waiting in the IDE.",
                    evidence={} if pending_review else {"output": (result.output or "")[:4000]},
                )
                _reg()._update_run_handoff_state(
                    run_id=run_id,
                    packet=update_packet,
                    handoff_event_id=handoff_event_id,
                    state="waiting_ide",
                    result={
                        "success": True,
                        "engine": result.engine,
                        "output": (result.output or "")[:4000],
                        "work_packet_path": getattr(result, "work_packet_path", "") or "",
                    },
                )
        except Exception:
            pass
        if run_id:
            try:
                from distr.core.db import get_session
                from distr.core.workflow.runtime_contract import lock_step_result_run

                with get_session() as db:
                    run = lock_step_result_run(db, int(run_id))
                    if run and run.status in {"running", "waiting"}:
                        try:
                            run_data = json.loads(run.run_data or "{}") or {}
                        except Exception:
                            run_data = {}
                        run_data["ide_handoff_pending"] = True
                        run_data["latest_ide_handoff"] = {
                            "backend_id": backend_id,
                            "work_packet_path": getattr(result, "work_packet_path", "") or "",
                            "execution_session_id": execution_session_id,
                        }
                        run.run_data = json.dumps(run_data)
                        db.commit()
            except Exception:
                pass
        return result
    try:
        from distr.core.orchestrator import record_backend_handoff

        update_packet = {
            **(handoff_packet or {}),
            "git_status_after": git_status_after,
        }
        record_backend_handoff(
            packet=update_packet,
            status="pending_review" if pending_review else "completed" if result.success else "failed",
            event_type="backend_handoff_updated",
            summary=(
                "The worker returned. Checking the approved scope."
                if pending_review else f"{backend.name or backend_id} completed the handoff."
                if result.success
                else f"{backend.name or backend_id} failed the handoff."
            ),
            evidence={} if pending_review else {
                "output": (result.output or "")[:4000],
                "error": (result.error or "")[:2000],
                "engine": result.engine,
            },
        )
        _reg()._update_run_handoff_state(
            run_id=run_id,
            packet=update_packet,
            handoff_event_id=handoff_event_id,
            state="completed" if result.success else "failed",
            result={
                "success": result.success,
                "engine": result.engine,
                "output": (result.output or "")[:4000],
                "error": (result.error or "")[:2000],
            },
        )
    except Exception:
        pass
    runner_checkpoint = None
    if not result.success:
        try:
            from distr.core.work_kernel.checkpoints import build_incomplete_checkpoint

            touched = list(workspace_state_delta.get("added") or []) + list(workspace_state_delta.get("modified") or [])
            runner_checkpoint = build_incomplete_checkpoint(
                status=_normalized_output_packet(result)["status"],
                error=str(result.error or ""),
                output_text=str(result.output or ""),
                files_changed=touched,
                stop_report=getattr(result, "stop_report", None),
            )
        except Exception:
            runner_checkpoint = None
    complete_execution_session(
        execution_session_id,
        success=result.success,
        status=_normalized_output_packet(result)["status"],
        output_packet=_normalized_output_packet(
            result,
            ticket_id=ticket_id,
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            audit_id=audit_id,
            model=selected_model,
            complexity=ticket_complexity,
            git_status_before=git_status_before,
            git_status_after=git_status_after,
            read_only_expected=read_only_expected,
            read_only_violation=bool(read_only_expected and workspace_state_delta.get("changed")),
            workspace_state_delta=workspace_state_delta,
            runtime_snapshot=runtime_snapshot,
            **({"handoff_checkpoint": runner_checkpoint} if runner_checkpoint else {}),
            **({"proactive_result_pending_review": True} if pending_review else {}),
        ),
        error=result.error,
    )
    try:
        from distr.core.project_cli_backends.policy_manager import _counts_as_model_health_failure
        from distr.core.qualification import (
            ProviderCertificationStore,
            record_provider_execution,
        )

        provider_id = str(
            task.adapter_options.get("model_provider") or backend_id
        ).strip().lower()
        capabilities = list(task.required_capabilities or [])
        if not capabilities and not read_only_expected:
            capabilities = ["code", "files"]
        record_provider_execution(
            ProviderCertificationStore(),
            provider=provider_id,
            model=selected_model,
            capabilities=capabilities,
            success=bool(result.success),
            route_failure=(
                not result.success
                and _counts_as_model_health_failure(result.error or result.output or "")
            ),
            evidence={
                "execution_session_id": execution_session_id,
                "backend_id": backend_id,
                "workflow_id": workflow_id,
                "run_id": run_id,
                "step_id": step_id,
                "ticket_id": ticket_id,
                "origin": origin,
                "success": bool(result.success),
                "error": str(result.error or "")[:1000],
            },
        )
    except Exception:
        logger.debug("Could not record provider execution certification", exc_info=True)
    try:
        from distr.core.agent_trace import record_agent_trace

        record_agent_trace(
            project_folder=task.folder,
            harness=backend_id,
            model=selected_model,
            prompt=instruction,
            success=bool(result.success),
            output=result.output or "",
            error=result.error or "",
            usage=result.usage if isinstance(result.usage, dict) else {},
            git_status_before=git_status_before,
            git_status_after=git_status_after,
            project_id=task.project_id,
            project_name=task.project_name,
            execution_session_id=execution_session_id,
            run_id=run_id,
            ticket_id=ticket_id,
            origin=origin,
        )
    except Exception:
        logger.debug("Could not record agent trace", exc_info=True)
    if str(backend_id or "").strip().lower() == "pi":
        try:
            from distr.core.cost_ledger import record_usage

            usage = result.usage if isinstance(result.usage, dict) else {}
            record_usage(
                run_id=int(run_id) if run_id is not None else None,
                ticket_id=int(ticket_id) if ticket_id is not None else None,
                project_id=int(task.project_id) if getattr(task, "project_id", None) is not None else None,
                worker_id=str(getattr(task, "worker_id", "") or "") or None,
                provider=str(task.adapter_options.get("model_provider") or "pi") or None,
                model=str(selected_model or task.model or "") or None,
                tokens_in=usage.get("tokens_in") or usage.get("prompt_tokens") or usage.get("input_tokens"),
                tokens_out=usage.get("tokens_out") or usage.get("completion_tokens") or usage.get("output_tokens"),
                tokens_total=usage.get("tokens_total") or usage.get("total_tokens"),
                source="harness",
                metadata={"origin": origin or "direct_pi", "backend": "pi"},
            )
        except Exception:
            logger.debug("cost_ledger.record_usage failed for direct pi run", exc_info=True)
    return result


def build_native_resume_command(
    backend_id: str,
    executable: str,
    session_id: str,
    *,
    prompt: str = "",
) -> list[str]:
    """Build a native CLI thread-resume command without requiring a manual nudge prompt."""
    bid = str(backend_id or "").strip().lower().replace("-", "_")
    sid = str(session_id or "").strip()
    if not sid:
        raise ValueError("session_id is required for native thread resume")
    nudge = (prompt or "").strip() or "Continue from where you left off."
    if bid in {"claude", "claude_code"}:
        return [executable, "--resume", sid, "-p", nudge]
    if bid == "codex":
        return [executable, "exec", "resume", sid, "--json", "--trust", nudge]
    if bid == "cursor":
        return [executable, "--trust", "--force", "--resume", sid, "-p", "--output-format", "stream-json", nudge]
    if bid == "opencode":
        return [executable, "run", "--session", sid, nudge]
    if bid == "pi":
        return [executable, "-p", "--mode", "json", "--session-id", sid, nudge]
    if bid in {"antigravity", "agy"}:
        return [executable, "--output-format", "stream-json", "--resume", sid, "--print", nudge]
    raise ValueError(f"Native thread resume is not supported for backend {backend_id!r}")


def __getattr__(name: str):
    return getattr(_reg(), name)

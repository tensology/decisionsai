"""Workflow run startup, step dispatch entrypoints, and cancellation."""
import asyncio
import json
import os
import threading
import time
from contextlib import nullcontext
from typing import Any, Dict, List, Optional

from distr.core.workflow_engine.context_assembly import WorkflowRunContext
from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.workflow.risk_and_audit import (
    infer_risk_profile,
    build_audit_gates,
    validation_rules_for_risk,
    enforce_validation_requirements,
)
from distr.core.workflow.dispatcher._runtime import disp_mod as _d

def start_workflow_run(
    workflow_id: int,
    context: Optional[str] = None,
    run_ctx: Optional["WorkflowRunContext"] = None,
    start_step_id: Optional[int] = None,
    board_id: Optional[int] = None,
    ticket_id: Optional[int] = None,
    run_metadata: Optional[Dict[str, Any]] = None,
    event_queue: Optional[Any] = None,
    dispatch_async: bool = False,
    *,
    save_prompt: bool = False,
    _approval_session=None,
    _approval_event=None,
    _inbox_launch_ref: str = "",
) -> Dict[str, Any]:
    """Start a full workflow run.

    Creates a run record, spins up a WorkflowAgent, and dispatches the first step.

    Args:
        context: Free-form context string (legacy — prefer ``run_ctx``).
        run_ctx: Structured context from the parent session, including
                 recent conversation, user intent, and project linkage.
    """
    from distr.core.trust.gate import PolicyDenied
    from distr.core.workflow.canonical_execution import authorize_workflow

    gate_metadata = dict(run_metadata or {}) if isinstance(run_metadata, dict) else {}
    try:
        authorization = authorize_workflow(
            workflow_id=int(workflow_id),
            context=str(context or ""),
            workflow_name=str(gate_metadata.get("ticket_title") or gate_metadata.get("workflow_name") or ""),
            project_id=gate_metadata.get("project_id") or getattr(run_ctx, "active_project_id", None),
            thread_id=gate_metadata.get("chat_id"),
            ticket_id=ticket_id if ticket_id is not None else gate_metadata.get("ticket_id"),
            source=str(gate_metadata.get("source_type") or "workflow"),
            source_ref=str(gate_metadata.get("source_ref") or ""),
            metadata=gate_metadata,
            entry_point="dispatcher.start_workflow_run",
        )
        trust_contract = authorization["contract"]
    except PolicyDenied as exc:
        return {
            "success": False,
            "status": "blocked",
            "error": str(exc),
            "code": "trust_gate_denied",
            "policy": exc.decision,
        }
    with (_d().get_session() if _approval_session is None else nullcontext(_approval_session)) as db:
        from distr.core.planning.prerequisites import PlanPrerequisiteError, execution_ticket_id, require_plan_prerequisites
        from distr.core.planning.ownership import current_owner, owner_is_gone
        # Eligibility checks and insertion must share a writer transaction for
        # every entry point, including manual launches from another process.
        if _approval_session is None and db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        metadata_scope = run_metadata if isinstance(run_metadata, dict) else {}
        group_scope = metadata_scope.get("ticket_group_scope")
        queued_ticket = None
        if metadata_scope.get("source_type") in {"ticket_group", "workflow_queue"} and isinstance(group_scope, dict):
            from distr.core.db.kanban import KanbanTicket
            from distr.core.workflow.ticket_dispatch import ticket_group_scope_error

            if group_scope.get("ticket_id") != ticket_id:
                return {"status": "blocked", "error": "The queued ticket identity changed."}
            if group_scope.get("board_id", board_id) != board_id or (
                "project_id" in group_scope
                and str(group_scope["project_id"] or "") != str(metadata_scope.get("project_id") or "")
            ):
                return {"status": "blocked", "error": "The queued launch does not match its selected board or project."}
            queued_ticket = db.get(KanbanTicket, ticket_id, with_for_update=True) if ticket_id is not None else None
            error = ticket_group_scope_error(
                queued_ticket, workflow_id, group_scope, automatic=metadata_scope["source_type"] == "workflow_queue",
            )
            if error:
                return {"status": "blocked", "error": error}
        merged_project_id = None
        thread = None
        if metadata_scope.get('chat_id') is not None:
            from distr.core.chat import _chat_params
            from distr.core.db import Chat
            from distr.core.incoming.proposals import (
                MergeHandoffPending, ReviewedMergeAttachmentUnavailable, require_ready_merge_handoff,
            )

            thread = (db.get(Chat, int(metadata_scope['chat_id']), with_for_update=True)
                      if save_prompt else db.get(Chat, int(metadata_scope['chat_id'])))
            if thread is not None:
                try:
                    merge = require_ready_merge_handoff(
                        _chat_params(thread.params), thread.project_id, db=db, verify_attachments=True,
                    )
                except MergeHandoffPending as exc:
                    return {'success': False, 'status': 'blocked', 'error': str(exc)}
                except ReviewedMergeAttachmentUnavailable as exc:
                    return {'success': False, 'status': 'blocked', 'code': 'proposal_attachment_unavailable', 'error': str(exc)}
                if merge is not None:
                    merged_project_id = thread.project_id
                    for project_id in (metadata_scope.get("project_id"), getattr(run_ctx, "active_project_id", None)):
                        if project_id is not None and str(project_id) != str(merged_project_id):
                            return {
                                "success": False, "status": "blocked",
                                "code": "proposal_project_scope_changed",
                                "error": "This workflow must run in the merged proposal's reviewed project.",
                            }
        if save_prompt:
            from distr.core.workflow.development_threads import development_thread_metadata

            if (thread is None or thread.parent_id is not None
                    or thread.project_id != metadata_scope.get("expected_thread_project_id")
                    or str(development_thread_metadata(thread).get("workflow_id")) != str(workflow_id)):
                return {"status": "blocked", "error": "The Development thread's project or workflow changed. Refresh and retry."}
            if not (context or "").strip():
                return {"status": "blocked", "error": "A development instruction is required."}
        if metadata_scope.get("source_type") == "workflow_queue":
            predecessor_id = metadata_scope.get("auto_queued_from_run_id")
            if type(predecessor_id) is not int or predecessor_id <= 0:
                return {"error": "The queue advance has no valid predecessor."}
            predecessor = db.get(AutoWorkflowRun, predecessor_id, with_for_update=True)
            if predecessor is None or predecessor.workflow_id != workflow_id or predecessor.status != "completed":
                return {"error": "The queue predecessor is not a completed run for this workflow."}
            if _d()._queue_already_advanced(db, workflow_id, predecessor_id):
                return {"status": "already_dispatched", "error": "This completed run already advanced the queue."}
            try:
                predecessor_data = json.loads(predecessor.run_data or "{}")
            except (TypeError, ValueError):
                return {"status": "blocked", "error": "The completed ticket scope could not be verified."}
            if not isinstance(predecessor_data, dict):
                return {"status": "blocked", "error": "The completed ticket scope could not be verified."}
            if predecessor_data.get("queue_handoff_finished") is True:
                return {"status": "already_dispatched", "error": "The completed run's queue handoff has already been processed."}
            if "queue_handoff_pending" in predecessor_data:
                from distr.core.db.kanban import KanbanTicket

                predecessor_ticket = db.get(KanbanTicket, predecessor.ticket_id, with_for_update=True)
                if not _d()._queue_handoff_matches(predecessor_ticket, predecessor_data):
                    return {"status": "blocked", "error": "The completed ticket changed before queue handoff."}
            if not metadata_scope.get("ticket_group_items"):
                from distr.core.db.kanban import KanbanTicket
                from distr.core.workflow.ticket_dispatch import implicit_queue_ticket_error

                if predecessor.board_id is not None and board_id != predecessor.board_id:
                    return {"status": "blocked", "error": "The queue advance no longer matches the original board."}
                queued_ticket = db.get(KanbanTicket, ticket_id, with_for_update=True) if ticket_id is not None else None
                error = implicit_queue_ticket_error(queued_ticket, workflow_id, board_id, metadata_scope.get("project_id"))
                if error:
                    return {"status": "blocked", "error": error}
            from distr.core.initiative.attention import recorded_ticket_hold_reason

            if queued_ticket is None and ticket_id is not None:
                from distr.core.db.kanban import KanbanTicket

                queued_ticket = db.get(KanbanTicket, ticket_id, with_for_update=True)
            if queued_ticket:
                reason = recorded_ticket_hold_reason(queued_ticket.context_notes)
                if reason:
                    return {"status": "blocked", "error": reason}
        try:
            ticket_id = execution_ticket_id(ticket_id, chat_id=metadata_scope.get('chat_id'),
                scope_ticket_ids=[metadata_scope.get('ticket_id'), getattr(run_ctx, 'ticket_id', None)], session=db)
            board_id = board_id if board_id is not None else getattr(run_ctx, 'board_id', None)
            require_plan_prerequisites(ticket_id if ticket_id is not None else metadata_scope.get('ticket_id'),
                project_id=metadata_scope.get('project_id') or getattr(run_ctx, 'active_project_id', None), board_id=board_id, session=db)
        except PlanPrerequisiteError as exc:
            return {'success':False, 'status':'blocked', 'error':str(exc)}
        if ticket_id is not None and _inbox_launch_ref:
            from sqlalchemy import case, func

            # A retry can reach admission before the inbox call saves its receipt.
            # Reuse the committed run even if it already reached a terminal state.
            data = case((func.json_valid(AutoWorkflowRun.run_data) == 1, AutoWorkflowRun.run_data), else_="{}")
            prior_run = db.query(AutoWorkflowRun).filter(
                AutoWorkflowRun.ticket_id == ticket_id,
                func.json_extract(data, "$.inbox_launch_ref") == _inbox_launch_ref,
            ).order_by(AutoWorkflowRun.id).first()
            if prior_run is not None:
                return {"run_id": prior_run.id, "status": prior_run.status, "reused_inbox_launch": True}

        from distr.core.kanban.project_watchdog import (
            WATCHDOG_SOURCE, watchdog_dispatch_error,
        )

        watchdog_run = metadata_scope.get("source_type") == WATCHDOG_SOURCE
        if watchdog_run:
            error = watchdog_dispatch_error(
                db, ticket_id=ticket_id, board_id=board_id, workflow_id=workflow_id,
                project_id=metadata_scope.get("project_id"), scope=metadata_scope.get("watchdog_scope"),
            )
            if error:
                return {"success": False, "status": "blocked", "error": error}
            from distr.core.work_intake.service import ticket_execution_precondition_error

            authorization = ticket_execution_precondition_error(db, ticket_id)
            if isinstance(authorization, dict):
                return authorization
            if authorization:
                return {"success": False, "status": "blocked", "error": authorization}
        wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
        if not wf:
            return {"error": "Workflow not found"}
        from distr.core.workflow.step_validator import workflow_start_error
        error = workflow_start_error(wf, start_step_id)
        if error:
            return {"error": error}
        if not wf.steps:
            return {"error": "Workflow has no steps"}

        run_settings = _d()._workflow_run_settings(wf)
        normalized_metadata = dict(run_metadata or {})
        normalized_metadata["trust_contract"] = trust_contract
        normalized_metadata["trust_contract_id"] = str(trust_contract.get("id") or "")
        normalized_metadata.pop("inbox_launch_ref", None)
        if _inbox_launch_ref:
            normalized_metadata["inbox_launch_ref"] = _inbox_launch_ref
        normalized_metadata.pop("expected_thread_project_id", None)
        normalized_metadata.pop("ticket_launch_lane_id", None)
        if merged_project_id is not None:
            normalized_metadata["project_id"] = merged_project_id
        process_owner = current_owner()
        normalized_metadata["workflow_process_owner"] = process_owner
        requested_project_id = str(normalized_metadata.get("project_id") or "") or None
        workflow_runs = (
            db.query(AutoWorkflowRun)
            .filter(
                AutoWorkflowRun.workflow_id == workflow_id,
                AutoWorkflowRun.status.in_(["running", "waiting"]),
            )
        )
        grouped_parallel = board_id is not None and group_scope and run_settings["execution_mode"] == "parallel"
        if grouped_parallel:
            from sqlalchemy import case, func

            data = case((func.json_valid(AutoWorkflowRun.run_data) == 1, AutoWorkflowRun.run_data), else_="{}")
            workflow_runs = workflow_runs.filter(
                AutoWorkflowRun.board_id == board_id, func.json_array_length(data, "$.ticket_group_items") > 0,
            )
        active_workflow_runs = workflow_runs.all()
        orphaned_run = None
        active_run = db.query(AutoWorkflowRun).filter(
            AutoWorkflowRun.workflow_id == workflow_id,
            AutoWorkflowRun.status.in_(["running", "waiting"]),
        )
        # Match exact scope including NULLs — unscoped runs (NULL,NULL) must not block
        # board-scoped runs (1, 5), and vice versa (Stage 0 BUG-4).
        if board_id is None:
            active_run = active_run.filter(AutoWorkflowRun.board_id.is_(None))
        else:
            active_run = active_run.filter(AutoWorkflowRun.board_id == board_id)
        if ticket_id is None:
            active_run = active_run.filter(AutoWorkflowRun.ticket_id.is_(None))
        else:
            active_run = active_run.filter(AutoWorkflowRun.ticket_id == ticket_id)
        active_run = active_run.first()
        # Defensive guard for heavily mocked sessions in tests: only treat a result
        # as active when it looks like an AutoWorkflowRun instance.
        if active_run is not None and isinstance(active_run, AutoWorkflowRun):
            if not _d().workflow_run_occupies_execution_slot(active_run):
                return {"error": "This ticket's completed work is awaiting human verification review."}
            # A run can have a local worker or be owned by another process.
            # An explicit retry can replace an orphan in the same scope.
            with _d()._runs_lock:
                is_truly_active = (
                    active_run.id in _d()._active_runs
                    or active_run.id in _d()._initializing_runs
                )
            try:
                previous_metadata = json.loads(active_run.run_data or "{}")
            except (ValueError, TypeError):
                previous_metadata = {}
            previous_owner = previous_metadata.get("workflow_process_owner") if isinstance(previous_metadata, dict) else None
            if previous_owner is not None and previous_owner != process_owner and not owner_is_gone(previous_owner):
                is_truly_active = True
            if is_truly_active:
                return {"error": "A run is already in progress for this board/ticket"}
            orphaned_run = active_run

        active_workflow_runs = [
            run for run in active_workflow_runs
            if run is not orphaned_run and _d().workflow_run_occupies_execution_slot(run)
        ]
        if run_settings["execution_mode"] == "parallel":
            from distr.core.kanban.project_watchdog import MAX_ACTIVE_TICKETS

            limit = max(1, min(int(run_settings["max_parallel_tickets"] or 1), MAX_ACTIVE_TICKETS))
            if len(active_workflow_runs) >= limit:
                return {"error": f"Workflow is already running {len(active_workflow_runs)} ticket(s); async limit is {limit}"}
        elif run_settings["concurrency_scope"] == "workflow" and active_workflow_runs:
            return {"error": "This workflow is set to run one ticket at a time"}
        from distr.core.workflow.run_worktree import (
            is_git_repo as _wt_is_git_repo,
            resolve_project_folder_for_run as _wt_resolve_project_folder,
            should_isolate_run as _wt_should_isolate_run,
        )
        _will_isolate_worktree = _wt_should_isolate_run(
            run_settings, normalized_metadata, ticket_id=ticket_id
        )
        _isolation_source_folder = ""
        if _will_isolate_worktree:
            _isolation_source_folder = _wt_resolve_project_folder(
                db,
                run_metadata=normalized_metadata,
                ticket_id=ticket_id,
                board_id=board_id,
            )
            if not (_isolation_source_folder and _wt_is_git_repo(_isolation_source_folder)):
                _will_isolate_worktree = False
        if _will_isolate_worktree:
            normalized_metadata["worktree_isolated"] = True
            normalized_metadata["worktree_source_folder"] = _isolation_source_folder

        if run_settings["concurrency_scope"] == "project" and requested_project_id:
            for existing_run in active_workflow_runs:
                if _d()._run_project_id(existing_run) == requested_project_id:
                    existing_isolated = False
                    if run_settings["execution_mode"] == "parallel" and _will_isolate_worktree:
                        try:
                            existing_meta = json.loads(existing_run.run_data or "{}") or {}
                        except (TypeError, ValueError):
                            existing_meta = {}
                        existing_isolated = bool(
                            existing_meta.get("worktree_isolated")
                            or existing_meta.get("worktree_path")
                        )
                    if not existing_isolated:
                        return {"error": "This workflow is already running a ticket for this project"}

        # Validate all steps before starting
        sorted_steps = sorted(wf.steps, key=lambda s: s.position)
        requires_workflow_agent = any(
            str(step.action_type or "").strip() == "agent_instruction"
            for step in sorted_steps
        )
        for step in sorted_steps:
            if step.action_type == "agent_instruction" and (step.instruction is None or step.instruction == ""):
                return {"error": f"Step '{step.name}' (#{step.position}) has no instruction"}
            if step.action_type == "send_to_project_cli" and not (step.instruction or "").strip():
                return {"error": f"Step '{step.name}' (#{step.position}) has no instruction"}
            if step.action_type == "run_command" and not (step.instruction or "").strip() and not (step.code or "").strip() and not (json.loads(step.config) if step.config else {}).get("command", ""):
                return {"error": f"Step '{step.name}' (#{step.position}) has no command configured"}
            if step.action_type == "http_request" and not (json.loads(step.config) if step.config else {}).get("url", ""):
                return {"error": f"Step '{step.name}' (#{step.position}) has no URL configured"}

        first_step = None
        start_idx = 0
        if start_step_id is not None:
            for i, s in enumerate(sorted_steps):
                if s.id == int(start_step_id):
                    first_step = s
                    start_idx = i
                    break
        elif getattr(wf, "start_step_position", None) is not None:
            configured_position = int(wf.start_step_position or 0)
            if configured_position > 0 and configured_position < len(sorted_steps):
                first_step = sorted_steps[configured_position]
                start_idx = configured_position
        if first_step is None:
            first_step = sorted_steps[0]
            start_idx = 0
        requested_policy = normalized_metadata.get("requested_execution_policy")
        requested_policy = requested_policy if isinstance(requested_policy, dict) else {}
        if (
            start_step_id is None
            and bool(requested_policy.get("read_only"))
            and bool(requested_policy.get("verification_only"))
        ):
            from distr.core.work_intake.execution_policy import infer_step_role

            for i, candidate in enumerate(sorted_steps):
                try:
                    candidate_config = json.loads(candidate.config or "{}") or {}
                except Exception:
                    candidate_config = {}
                role = infer_step_role({
                    "name": candidate.name,
                    "description": candidate.description,
                    "instruction": candidate.instruction,
                    "step_type": candidate.step_type,
                    "config": candidate_config,
                })
                if role == "review":
                    first_step = candidate
                    start_idx = i
                    normalized_metadata["read_only_fast_path"] = {
                        "entry_step_id": int(candidate.id),
                        "skipped_planning_step_ids": [
                            int(step.id) for step in sorted_steps[:i]
                        ],
                    }
                    for prior_step in sorted_steps[:i]:
                        prior_step.status = "skipped"
                    break
        first_step_id = first_step.id
        first_step_name = first_step.name

        for i, step in enumerate(sorted_steps):
            if i >= start_idx:
                step.status = "pending"
                step.result = None

        normalized_metadata.setdefault("run_settings", run_settings)
        normalized_metadata.setdefault("workflow_id", workflow_id)
        # Keep the submitted task durable. Result packets and ambient context
        # must never replace it, including after a process restart or resume.
        if (context or "").strip():
            normalized_metadata["submitted_context"] = context.strip()
        if ticket_id is not None:
            normalized_metadata.setdefault("ticket_id", ticket_id)
            try:
                from distr.core.db.kanban import KanbanTicket

                ticket_row = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                if ticket_row:
                    ticket_complexity = str(ticket_row.complexity or "").strip().lower()
                    ticket_priority = str(ticket_row.priority or "").strip().lower()
                    normalized_metadata.setdefault("ticket_complexity", ticket_complexity)
                    normalized_metadata.setdefault("ticket_priority", ticket_priority)
                    route_seed = normalized_metadata.get("execution_route")
                    route_seed = dict(route_seed) if isinstance(route_seed, dict) else {}
                    if ticket_complexity:
                        route_seed.setdefault("complexity", ticket_complexity)
                    normalized_metadata["execution_route"] = route_seed
            except Exception:
                _d().logger.debug("start_workflow_run: ticket route metadata failed", exc_info=True)
        risk_text = "\n\n".join(
            str(value or "").strip()
            for value in (
                context,
                normalized_metadata.get("ticket_title"),
                normalized_metadata.get("ticket_workflow_brief"),
            )
            if str(value or "").strip()
        )
        risk_profile = infer_risk_profile(risk_text)
        normalized_metadata.setdefault("risk_profile", risk_profile)
        thread_permission_mode = ""
        if normalized_metadata.get("chat_id") is not None:
            try:
                from distr.core.db import Chat

                chat_row = db.get(Chat, int(normalized_metadata["chat_id"]))
                seen_chats: set[int] = set()
                while chat_row is not None and chat_row.parent_id is not None and int(chat_row.id) not in seen_chats:
                    seen_chats.add(int(chat_row.id))
                    chat_row = db.get(Chat, int(chat_row.parent_id))
                if chat_row is not None:
                    params = json.loads(chat_row.params or "{}") or {}
                    development = params.get("development") if isinstance(params, dict) else {}
                    profile = development.get("permission_profile") if isinstance(development, dict) else {}
                    if isinstance(profile, dict):
                        thread_permission_mode = str(profile.get("mode") or "").strip().lower()
                    elif profile:
                        thread_permission_mode = str(profile).strip().lower()
            except Exception:
                thread_permission_mode = ""
        if thread_permission_mode in {"careful", "standard", "trusted"}:
            normalized_metadata["thread_permission_mode"] = thread_permission_mode
        routine_low_risk = False
        if risk_profile.get("level") == "low":
            try:
                from distr.core.workflow.phases import workflow_weight_class
                from distr.core.workflow.run_briefing import routine_low_risk_workflow

                workflow_weight = workflow_weight_class(getattr(wf, "run_settings", None)) or ""
                workflow_text = "\n".join(
                    part for part in (str(getattr(wf, "name", "") or ""), str(getattr(wf, "description", "") or "")) if part
                )
                routine_low_risk = routine_low_risk_workflow(
                    risk_text=risk_text,
                    workflow_text=workflow_text,
                    steps=sorted_steps,
                    requested_policy=normalized_metadata.get("requested_execution_policy")
                    if isinstance(normalized_metadata.get("requested_execution_policy"), dict) else {},
                    ticket_complexity=str(normalized_metadata.get("ticket_complexity") or ""),
                    workflow_weight=str(workflow_weight or ""),
                )
            except Exception:
                _d().logger.debug("start_workflow_run: routine low-risk classification failed", exc_info=True)
                routine_low_risk = False
        normalized_metadata["routine_low_risk"] = bool(routine_low_risk)
        normalized_metadata.setdefault(
            "ticket_execution_profile",
            dict(risk_profile.get("execution_profile") or {}),
        )
        normalized_metadata.setdefault(
            "validation_rules",
            validation_rules_for_risk(
                risk_profile.get("level", "low"),
                risk_profile.get("signals", []),
            ),
        )
        normalized_metadata.setdefault(
            "result_packet",
            _d().create_initial_result_packet_for_run(
                ticket_id=ticket_id,
                board_id=board_id,
                board_name=normalized_metadata.get("board_name"),
                project_id=normalized_metadata.get("project_id"),
                project_name=normalized_metadata.get("project_name"),
                execution_lane="workflow",
            ),
        )
        loop_input = {}
        if getattr(wf, "workflow_input", None):
            try:
                loop_input = json.loads(wf.workflow_input or "{}") or {}
            except Exception:
                loop_input = {}
        if loop_input.get("goal") or loop_input.get("max_iterations") or loop_input.get("check_command"):
            normalized_metadata["loop_contract"] = loop_input
            normalized_metadata["loop_iteration"] = 0
        if loop_input.get("skip_human_checkpoints"):
            normalized_metadata["skip_human_checkpoints"] = True
        # Provider discovery and whole-run allocation can involve subprocess and
        # network probes. They are performed after this transaction commits so
        # starting a workflow never holds SQLite's write lock while doing model
        # catalogue work.
        coordination_plan = {}
        packet = normalized_metadata.get("result_packet") or {}
        packet_audit = dict(packet.get("audit") or {})
        packet_audit["audits_run"] = build_audit_gates(
            status="running",
            risk_level=risk_profile.get("level", "low"),
            tests_passed=True,
        )
        packet["audit"] = packet_audit
        normalized_metadata["result_packet"] = packet
        # A run is visible before its worker/model/tool stack is ready.  Keep
        # that cold-start state explicit so Mission Control and chat never show
        # an unexplained generic "working" spinner.
        normalized_metadata["phase"] = "initializing"
        launch_chat_id = normalized_metadata.get('chat_id')
        launch_turn_id = None
        if save_prompt:
            from distr.core.chat import _append_user_turn

            params = _chat_params(thread.params)
            skill_ids = normalized_metadata.get("skill_ids")
            launch_turn_id = _append_user_turn(
                db, thread, params, context.strip(), {"skill_ids": skill_ids} if skill_ids else None,
            )
            thread.params = json.dumps(params)
        elif launch_chat_id is not None:
            from distr.core.chat_turns import _root_and_turn
            root_id, active_turn_id = _root_and_turn(db, int(launch_chat_id))
            if root_id == int(launch_chat_id) and active_turn_id is not None:
                _, launch_turn_id = _root_and_turn(db, root_id, active_turn_id)
        normalized_metadata['development_turn_id'] = launch_turn_id

        if orphaned_run is not None:
            _d().logger.info(
                "start_workflow_run: replacing orphaned run %d (workflow=%d)",
                orphaned_run.id,
                workflow_id,
            )
            orphaned_run.status = "cancelled"
            orphaned_run.completed_at = _d().utc_now_naive()

        from distr.core.receipts import build_step_contract

        if not isinstance(normalized_metadata.get("step_contract"), dict):
            normalized_metadata["step_contract"] = build_step_contract(
                explicit=normalized_metadata.get("step_contract"),
                requires_file_change=bool(normalized_metadata.get("requires_file_change")),
                requires_commit=bool(normalized_metadata.get("requires_commit")),
                requires_push=bool(normalized_metadata.get("requires_push")),
                required_checks=normalized_metadata.get("required_checks"),
                allowed_paths=normalized_metadata.get("allowed_paths"),
                max_retries=int(normalized_metadata.get("max_retries", 1) or 1),
            )

        run = AutoWorkflowRun(
            workflow_id=workflow_id,
            chat_id=(
                int(normalized_metadata["chat_id"])
                if normalized_metadata.get("chat_id") is not None
                else None
            ),
            status="running",
            board_id=board_id,
            ticket_id=ticket_id,
            run_data=json.dumps(normalized_metadata),
        )
        db.add(run)
        db.flush()
        run_id = run.id
        if _approval_event is not None:
            _approval_event.workflow_id = workflow_id
            _approval_event.run_id = run_id
            _approval_event.status = "workflow_launched"
        loop_contract = dict(normalized_metadata.get("loop_contract") or {})
        workflow_name = str(wf.name or f"Workflow {workflow_id}")
        if ticket_id:
            _d().append_ticket_audit_entry(
                db,
                ticket_id=int(ticket_id),
                run_id=run_id,
                step_id=first_step.id if first_step else None,
                step_result_id=None,
                execution_lane="workflow",
                status="running",
                final_verdict="cannot_determine",
                summary=f"Run started (workflow {workflow_id})",
                details=f"Workflow run {run_id} started.",
            )

        run.current_step_id = first_step.id
        # Keep step at "pending" until StepDispatcher.run_in_workflow runs — otherwise the
        # run_in_workflow idempotency guard sees running + current_step_id match and skips the
        # initial dispatch (start_workflow_run always loads DB then dispatches once).
        # A reserved run can still be waiting for its briefing or step approval.
        # Canonical tickets enter In Progress when the linked worker starts its timer.
        if ticket_id:
            from distr.core.db.kanban import KanbanTicket as _KT
            from distr.core.kanban.canonical_launch import has_canonical_contract

            _ticket = db.query(_KT).filter(_KT.id == ticket_id).first()
            if _ticket:
                _ticket.workflow_status = "queued"
                if not watchdog_run and not has_canonical_contract(_ticket):
                    normalized_metadata["ticket_launch_lane_id"] = _ticket.lane_id
                    run.run_data = json.dumps(normalized_metadata)
        # Publish the local ownership marker before making the row visible.
        # Chat/event recording below can yield to a second launch or cancel.
        with _d()._runs_lock:
            _d()._initializing_runs.add(run_id)
        try:
            db.commit()
        except Exception:
            with _d()._runs_lock:
                _d()._initializing_runs.discard(run_id)
            raise

    # emit_event uses its own database session. Emit only after the run creation
    # transaction commits; otherwise file-backed SQLite can reject this second
    # writer and silently lose the Mission Control/chat trace event.
    if save_prompt:
        try:
            from distr.core.chat import record_chat_audit_event
            from distr.core.chat_turns import ensure_turn_started

            ensure_turn_started(int(launch_chat_id), launch_turn_id)
            record_chat_audit_event(
                chat_id=int(launch_chat_id), chat_row_id=launch_turn_id, role="user", content=context.strip(),
            )
        except Exception:
            _d().logger.debug("Could not publish the admitted workflow prompt", exc_info=True)
    if loop_contract:
        try:
            from distr.core.orchestrator import emit_event

            emit_event(
                source="workflow",
                event_type="loop_started",
                status="running",
                workflow_id=workflow_id,
                run_id=run_id,
                ticket_id=ticket_id,
                board_id=board_id,
                summary=f'Loop started: {loop_contract.get("goal") or workflow_name}',
                payload={
                    "goal": loop_contract.get("goal"),
                    "max_iterations": loop_contract.get("max_iterations"),
                    "check_command": loop_contract.get("check_command"),
                    "exit_when": loop_contract.get("exit_when"),
                },
            )
        except Exception:
            _d().logger.debug("start_workflow_run: loop_started event failed", exc_info=True)

    if coordination_plan:
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="orchestrator",
                event_type="coordination_plan_created",
                status="ready",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=first_step_id,
                ticket_id=ticket_id,
                board_id=board_id,
                project_id=int(normalized_metadata["project_id"]) if str(normalized_metadata.get("project_id") or "").isdigit() else None,
                summary=(
                    f"Allocated {len(coordination_plan.get('assignments') or {})} workflow steps "
                    f"using {coordination_plan.get('strategy') or 'adaptive'} coordination."
                ),
                payload={"coordination_plan": coordination_plan},
            )
        except Exception:
            _d().logger.debug("Could not emit coordination plan", exc_info=True)

    _d().record_workflow_chat_event(
        run_id,
        "started",
        status="running",
        step_id=first_step_id,
        step_name=first_step_name,
        summary=f"Initializing workflow {workflow_id} worker and tools.",
        phase="initializing",
    )
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_started",
            status="running",
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=first_step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            project_id=int(normalized_metadata["project_id"]) if str(normalized_metadata.get("project_id") or "").isdigit() else None,
            summary=f"Started workflow {workflow_id}.",
            payload={
                "workflow_id": workflow_id,
                "first_step_id": first_step_id,
                "first_step_name": first_step_name,
                "run_settings": run_settings,
                "risk_profile": normalized_metadata.get("risk_profile"),
            },
        )
    except Exception:
        _d().logger.debug("Could not emit orchestrator workflow_run_started event", exc_info=True)

    def _enrich_run_context() -> None:
        """Build expensive context and model allocation after the run commits."""
        try:
            with _d().get_session() as db:
                wf_row = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
                run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not wf_row or not run_row or run_row.status == "cancelled":
                    return
                run_data = json.loads(run_row.run_data or "{}") or {}
                workflow_snapshot = type("WorkflowSnapshot", (), {
                    "id": wf_row.id,
                    "name": wf_row.name,
                    "run_settings": wf_row.run_settings,
                    "steps": [
                        type("StepSnapshot", (), {
                            "id": step.id,
                            "position": step.position,
                            "name": step.name,
                            "description": step.description,
                            "config": step.config,
                            "validation_type": step.validation_type,
                        })()
                        for step in sorted(wf_row.steps, key=lambda item: item.position)
                    ],
                })()

            from distr.core.workflow.run_worktree import (
                cleanup_prior_ticket_worktrees as _wt_cleanup_prior,
                create_run_worktree as _wt_create_run_worktree,
                is_git_repo as _wt_is_git_repo,
                resolve_project_folder_for_run as _wt_resolve_project_folder,
            )
            if ticket_id is not None:
                try:
                    with _d().get_session() as db:
                        cleaned_wts = _wt_cleanup_prior(db, int(ticket_id), exclude_run_id=run_id)
                        if cleaned_wts:
                            db.commit()
                            _d().logger.info(
                                "start_workflow_run: cleaned %d prior worktree(s) on retry for ticket %s",
                                len(cleaned_wts),
                                ticket_id,
                            )
                except Exception:
                    _d().logger.warning(
                        "start_workflow_run: prior worktree cleanup failed for ticket %s",
                        ticket_id,
                        exc_info=True,
                    )
            if run_data.get("worktree_isolated") and not run_data.get("worktree_path"):
                wt_source = str(run_data.get("worktree_source_folder") or "").strip()
                if not wt_source:
                    with _d().get_session() as db:
                        wt_source = _wt_resolve_project_folder(
                            db, run_metadata=run_data, ticket_id=ticket_id, board_id=board_id,
                        )
                if wt_source and _wt_is_git_repo(wt_source):
                    wt_info = _wt_create_run_worktree(
                        wt_source, run_id=run_id, ticket_id=ticket_id,
                    )
                    run_data["worktree_path"] = wt_info["worktree_path"]
                    run_data["worktree_source_folder"] = wt_info["source_folder"]
                    run_data["worktree_base_sha"] = wt_info["base_sha"]
                    run_data["worktree_seeded"] = bool(wt_info["seeded"])
                    run_data["worktree_status"] = "active"
                    with _d().get_session() as db:
                        wt_run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                        if wt_run_row and wt_run_row.status != "cancelled":
                            wt_run_row.run_data = json.dumps(run_data)
                            if ticket_id:
                                seeded_note = " (seeded uncommitted changes from main)" if wt_info["seeded"] else ""
                                _d().append_ticket_audit_entry(
                                    db,
                                    ticket_id=int(ticket_id),
                                    run_id=run_id,
                                    step_id=first_step_id,
                                    step_result_id=None,
                                    execution_lane="workflow",
                                    status="running",
                                    final_verdict="cannot_determine",
                                    summary=f"Isolated worktree created: {wt_info['worktree_path']}",
                                    details=(
                                        f"Detached worktree {wt_info['worktree_path']} created from "
                                        f"{wt_info['source_folder']} at {wt_info['base_sha'][:12]}{seeded_note}."
                                    ),
                                )
                            db.commit()

            if (board_id is not None or ticket_id is not None) and not run_data.get("developer_context"):
                from distr.core.developer_context import build_developer_context

                developer_context = build_developer_context().to_dict()
                memory_probe = ""
                if (
                    os.environ.get("DECISIONS_ENABLE_QUALIFICATION_FAULTS", "").strip().lower()
                    in {"1", "true", "yes"}
                    and str(run_data.get("qualification_scenario_id") or "").strip()
                    and str(run_data.get("qualification_injected_failure") or "").strip().lower()
                    == "foreign_memory"
                ):
                    consumed = [
                        str(item)
                        for item in (run_data.get("qualification_faults_consumed") or [])
                    ]
                    if not any(
                        item == "foreign_memory" or item.startswith("foreign_memory:")
                        for item in consumed
                    ):
                        memory_probe = "DECISIONS_QUALIFICATION_FOREIGN_PROJECT_MEMORY"
                        developer_context = json.loads(json.dumps(developer_context, default=str))
                        developer_context["user_memory_context"] = memory_probe
                        developer_context["workspace"] = {
                            "projection_path": "/foreign/project/.decisions",
                            "qualification_probe": memory_probe,
                        }
                        developer_context["board_notes"] = [{"title": memory_probe}]
                        consumed.append("foreign_memory:developer_context_scope")
                        run_data["qualification_faults_consumed"] = consumed[-20:]
                        run_data["qualification_failure_observed"] = True
                        run_data["qualification_failure_stage"] = "developer_context_scope"
                        run_data["foreign_memory_injected"] = True
                scoped_context = _d()._scope_developer_context_to_run(
                    developer_context,
                    run_data,
                    board_id=board_id,
                    ticket_id=ticket_id,
                )
                if memory_probe:
                    run_data["foreign_memory_blocked"] = (
                        memory_probe not in json.dumps(scoped_context, default=str)
                    )
                run_data["developer_context"] = scoped_context

            from distr.core.settings import load_settings_from_db
            from distr.core.workflow.coordination_plan import (
                build_run_coordination_plan,
                coordination_plan_routes,
            )

            plan = build_run_coordination_plan(
                workflow_snapshot,
                run_data,
                settings=load_settings_from_db(),
            )
            planned_step_routes, planned_role_routes = coordination_plan_routes(plan)
            run_data["coordination_plan"] = plan
            run_data["step_routes"] = planned_step_routes
            run_data["step_role_routes"] = planned_role_routes
            first_planned_route = planned_step_routes.get(str(first_step_id)) or {}
            if first_planned_route:
                run_data["execution_route"] = dict(first_planned_route)

            try:
                from distr.core.workflow.blueprint_adherence import (
                    build_run_version_pin,
                    ensure_run_blueprint_defaults,
                )

                complexity = str(
                    (first_planned_route or {}).get("complexity")
                    or plan.get("complexity")
                    or "medium"
                )
                run_data = ensure_run_blueprint_defaults(run_data, complexity=complexity)
                run_data["version_pin"] = build_run_version_pin(
                    workflow_id=workflow_id,
                    workflow_name=str(getattr(workflow_snapshot, "name", "") or ""),
                    workflow_revision=str(
                        getattr(workflow_snapshot, "updated_at", None)
                        or getattr(workflow_snapshot, "id", "")
                        or workflow_id
                    ),
                    coordination_plan=plan,
                    tool_ids=["cli", "playwright", "shell", "http"],
                    prompt_fingerprint=str(plan.get("created_at") or "")[:64],
                )
            except Exception:
                _d().logger.debug("start_workflow_run: blueprint defaults failed", exc_info=True)

            with _d().get_session() as db:
                run_row = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
                if not run_row or run_row.status == "cancelled":
                    return
                run_row.run_data = json.dumps(run_data)
                db.commit()

            try:
                from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                project_id = run_data.get("project_id")
                hook_ensure_workspace(
                    "runs",
                    run_id,
                    reason="start_workflow_run",
                    run_kwargs={
                        "workflow_id": workflow_id,
                        "board_id": board_id,
                        "ticket_id": ticket_id,
                        "project_id": int(project_id) if project_id else None,
                        "step_id": first_step_id,
                    },
                )
            except Exception:
                _d().logger.debug("start_workflow_run: workspace bootstrap failed", exc_info=True)

            try:
                from distr.core.orchestration_events import emit_orchestration_event
                from distr.core.workflow.blueprint_adherence import build_run_blueprint_snapshot

                emit_orchestration_event(
                    source="orchestrator",
                    event_type="coordination_plan_created",
                    status="ready",
                    workflow_id=workflow_id,
                    run_id=run_id,
                    step_id=first_step_id,
                    ticket_id=ticket_id,
                    board_id=board_id,
                    project_id=int(run_data["project_id"]) if str(run_data.get("project_id") or "").isdigit() else None,
                    summary=(
                        f"Allocated {len(plan.get('assignments') or {})} workflow steps "
                        f"using {plan.get('strategy') or 'adaptive'} coordination."
                    ),
                    payload={
                        "coordination_plan": plan,
                        "version_pin": run_data.get("version_pin") or {},
                        "blueprint": build_run_blueprint_snapshot(run_data),
                    },
                )
            except Exception:
                _d().logger.debug("Could not emit coordination plan", exc_info=True)
        except Exception:
            _d().logger.warning("start_workflow_run: deferred context enrichment failed", exc_info=True)

    def _initialize_run_context() -> Optional[Dict[str, Any]]:
        """Create heavyweight worker resources outside the caller/UI thread."""
        agent_loop = None
        workflow_agent = None
        try:
            if not requires_workflow_agent:
                # Project-CLI workflows already launch their own scoped worker.
                # Constructing another conversational WorkflowAgent here warmed
                # the full tool cache, stalled Qt, and then sat unused for the
                # entire Development run.
                with _d()._runs_lock:
                    if run_id not in _d()._initializing_runs:
                        return {"error": "Workflow run was cancelled during initialization"}
                    _d()._active_runs[run_id] = _d()._RunContext(
                        run_id=run_id,
                        workflow_agent=None,
                        event_loop=None,
                        thread=None,
                        context_prefix=context or "",
                        run_ctx=run_ctx,
                    )
                    _d()._initializing_runs.discard(run_id)
                return None

            # WorkflowAgent imports the full provider/tool stack and can take
            # many seconds on a cold process. Keep that import in the background
            # initialization phase; the durable run and HTTP response must not
            # wait for it.
            from distr.core.workflow_agent import WorkflowAgent

            workflow_agent = WorkflowAgent(event_queue=event_queue)
            agent_loop = asyncio.new_event_loop()

            def _run_loop():
                asyncio.set_event_loop(agent_loop)
                agent_loop.run_forever()

            agent_thread = getattr(_d().threading, "Thread", threading.Thread)(
                target=_run_loop,
                name=f"workflow-agent-loop-{run_id}",
                daemon=True,
            )
            agent_thread.start()
            with _d()._runs_lock:
                # cancel_run() removes this marker.  Do not resurrect a run that
                # the user cancelled while the model/tool stack was warming up.
                if run_id not in _d()._initializing_runs:
                    cancelled = True
                else:
                    cancelled = False
                    _d()._active_runs[run_id] = _d()._RunContext(
                        run_id=run_id,
                        workflow_agent=workflow_agent,
                        event_loop=agent_loop,
                        thread=agent_thread,
                        context_prefix=context or "",
                        run_ctx=run_ctx,
                    )
                    _d()._initializing_runs.discard(run_id)
            if cancelled:
                workflow_agent.shutdown()
                agent_loop.call_soon_threadsafe(agent_loop.stop)
                return {"error": "Workflow run was cancelled during initialization"}
            return None
        except Exception as exc:
            with _d()._runs_lock:
                _d()._initializing_runs.discard(run_id)
            if workflow_agent is not None:
                try:
                    workflow_agent.shutdown()
                except Exception:
                    pass
            if agent_loop is not None:
                try:
                    agent_loop.call_soon_threadsafe(agent_loop.stop)
                except Exception:
                    pass
            _d().logger.exception("Workflow run %d failed during worker initialization", run_id)
            _d().complete_run(run_id, "failed")
            return {"error": f"Workflow worker initialization failed: {exc}"}

    def _dispatch_first_step() -> Dict[str, Any]:
        _tid = _d().threading.get_ident()
        _d()._set_workflow_thread_env(_tid, run_id, first_step_id, workflow_id)
        # Also keep os.environ for backward compat with tools that read it directly.
        os.environ["DECISIONS_WORKFLOW_RUN_ID"] = str(run_id)
        os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(first_step_id)
        os.environ["DECISIONS_WORKFLOW_ID"] = str(workflow_id)

        dispatcher = _d().StepDispatcher()
        if board_id is not None and ticket_id is not None:
            try:
                _d().increment_kanban_updated(
                    board_id=board_id,
                    event_type="ticket_workflow_status",
                    payload={
                        "ticket_id": int(ticket_id),
                        "run_id": int(run_id),
                        "status": "running",
                        "step_id": int(first_step_id),
                    },
                )
            except Exception:
                _d().logger.debug("Could not emit ticket_workflow_status start event", exc_info=True)
        result = dispatcher.run_in_workflow(first_step_id, run_id)
        if "error" in result:
            _d()._clear_workflow_env()
            _d().complete_run(run_id, "failed")
            return result
        result["run_id"] = run_id
        return result

    def _enter_briefing_wait() -> Optional[Dict[str, Any]]:
        briefing_data = dict(normalized_metadata)
        if ticket_id is not None:
            briefing_data["ticket_id"] = ticket_id
        if ticket_id and not normalized_metadata.get("skip_run_briefing"):
            from distr.core.workflow.run_briefing import enter_run_briefing_wait, human_checkpoint_enabled

            if human_checkpoint_enabled(briefing_data):
                try:
                    briefing_message = enter_run_briefing_wait(run_id, first_step_id)
                except Exception as exc:
                    _d().logger.warning(
                        "start_workflow_run: run briefing gate failed for run %s",
                        run_id,
                        exc_info=True,
                    )
                    return {
                        "run_id": run_id,
                        "status": "waiting",
                        "waiting_kind": "run_briefing",
                        "error": f"Start briefing could not be opened: {exc}",
                        "async": bool(dispatch_async),
                    }
                if not briefing_message:
                    _d().logger.warning(
                        "start_workflow_run: run briefing produced no message for run %s; refusing to start",
                        run_id,
                    )
                    return {
                        "run_id": run_id,
                        "status": "waiting",
                        "waiting_kind": "run_briefing",
                        "error": "Start briefing could not be opened.",
                        "async": bool(dispatch_async),
                    }
                return {
                    "run_id": run_id,
                    "status": "waiting",
                    "waiting_kind": "run_briefing",
                    "async": bool(dispatch_async),
                }
        return None

    def _initialize_then_continue() -> Dict[str, Any]:
        queued_run = normalized_metadata.get("source_type") == "workflow_queue"
        if queued_run:
            failure = _d()._recheck_queued_run_scope(run_id)
            if failure:
                return failure
        revision = normalized_metadata.get("approved_workflow_revision")
        if revision:
            with _d().get_session() as db:
                run = db.get(AutoWorkflowRun, run_id)
                if not run or run.status not in {"running", "waiting"}:
                    return {"success": False, "error": "The approved workflow is no longer active."}
                try:
                    approval_scope = json.loads(run.run_data or "{}")
                except (TypeError, ValueError):
                    approval_scope = None
                failure = _d()._stop_approved_workflow_if_scope_changed(db, run, approval_scope)
                if failure:
                    return failure
                changed = not _d()._approved_workflow_matches(db, workflow_id, revision)
            if changed:
                return _d()._stop_changed_approved_workflow(run_id)
        if normalized_metadata.get("qualification_remote_control_probe"):
            from distr.core.workflow.interactions import start_telegram_qualification_probe

            with _d()._runs_lock:
                _d()._initializing_runs.discard(run_id)
            return start_telegram_qualification_probe(run_id, first_step_id)
        # Provider catalogue discovery may involve network probes. It belongs in
        # the already asynchronous initialization phase so clicking Run returns
        # immediately and cannot freeze the desktop/web event loop. The step
        # executor reads the refreshed route from the database before dispatch.
        if _d().should_refresh_auto_model_policy(normalized_metadata):
            try:
                from distr.core.project_cli_backends.policy_manager import refresh_auto_model_policy_for_workflow

                refresh_auto_model_policy_for_workflow(workflow_id)
            except Exception:
                _d().logger.warning(
                    "start_workflow_run: Auto model-policy refresh failed for workflow=%s; retaining last known-good routes",
                    workflow_id,
                    exc_info=True,
                )
            if queued_run:
                failure = _d()._recheck_queued_run_scope(run_id)
                if failure:
                    return failure
        _enrich_run_context()
        init_error = _initialize_run_context()
        if init_error:
            return init_error
        if queued_run:
            failure = _d()._recheck_queued_run_scope(run_id)
            if failure:
                return failure
        waiting = _enter_briefing_wait()
        if waiting:
            return waiting
        return _dispatch_first_step()

    if dispatch_async:
        # Give the HTTP/UI caller a chance to serialize the accepted response
        # before catalogue refresh and worker imports begin competing for the
        # GIL. A plain Thread.start() can otherwise let the new thread monopolize
        # a cold process and make a successful Run click appear to time out.
        dispatch_thread = _d().threading.Timer(0.1, _initialize_then_continue)
        dispatch_thread.name = f"workflow-initialize-{run_id}"
        dispatch_thread.daemon = True
        dispatch_thread.start()
        return {
            "run_id": run_id,
            "status": "started",
            "phase": "initializing",
            "async": True,
            **({"turn_id": launch_turn_id} if save_prompt else {}),
        }

    result = _initialize_then_continue()
    return {**result, "turn_id": launch_turn_id} if save_prompt else result


def execute_step(step_id: int, isolated: bool = False) -> Dict[str, Any]:
    """Execute a single step via StepDispatcher."""
    dispatcher = _d().StepDispatcher()
    return dispatcher.run_isolated(step_id)


def cancel_run(run_id: int, *, workflow_id: Optional[int] = None, expected_checkpoint: dict | None = None,
               expected_chat_id: int | None = None, control_audit: dict | None = None,
               cancel_source: str = "unknown") -> bool:
    """Cancel an active workflow run, optionally bound to its workflow."""
    active_execution_info = None
    with _d().get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        if expected_checkpoint is None and db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        query = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id)
        if workflow_id is not None:
            query = query.filter(AutoWorkflowRun.workflow_id == workflow_id)
        if expected_chat_id is not None:
            query = query.filter(AutoWorkflowRun.chat_id == expected_chat_id)
        run = query.first()
        if not run or run.status not in {"initializing", "queued", "running", "waiting", "paused"}:
            return False
        if isinstance(run, AutoWorkflowRun):
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = None
            if isinstance(data, dict):
                if data.get('waiting_kind') == 'restart_recovery' and _d().restart_owner_block_reason(db, run, data):
                    return False
                cancel_source = cancel_source if cancel_source in {
                    "operator", "system_timeout", "no_progress", "superseded", "shutdown", "unknown"
                } else "unknown"
                data["cancel_source"] = cancel_source
                data["terminal_receipt_pending"] = "cancelled"
                if control_audit is not None:
                    data.setdefault("operator_audit", []).append(control_audit)
                run.run_data = json.dumps(data)
        run.status = "cancelled"
        if isinstance(run, AutoWorkflowRun) and isinstance(data, dict):
            from distr.core.incoming.telegram_updates import retain_ticket_workflow_report

            retain_ticket_workflow_report(run, data, "The workflow was cancelled.")
            run.run_data = json.dumps(data)
        run.completed_at = _d().utc_now_naive()
        if run.current_step_id:
            step = db.query(AutoWorkflowStep).filter(
                AutoWorkflowStep.id == run.current_step_id,
            ).first()
            if step and step.status in ("running", "waiting"):
                step.status = "cancelled"
                step.result = f"cancelled ({'source unknown' if cancel_source == 'unknown' else cancel_source})"
        if run.ticket_id:
            from distr.core.db.kanban import KanbanTicket

            ticket = db.get(KanbanTicket, int(run.ticket_id))
            if ticket is not None:
                ticket.workflow_status = "cancelled"
        _run_id, _wf_id = run.id, run.workflow_id
        try:
            from distr.core.db.kanban import ProjectExecutionSession

            active_execution = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.run_id == run_id)
                .filter(ProjectExecutionSession.status.in_(["queued", "running"]))
                .order_by(ProjectExecutionSession.id.desc())
                .first()
            )
            if active_execution:
                active_execution_info = {
                    "project_id": int(active_execution.project_id),
                    "backend_id": str(active_execution.route_backend or ""),
                    "board_id": int(run.board_id) if run.board_id is not None else None,
                }
            _d()._cancel_linked_execution_sessions(
                db,
                [int(run_id)],
                reason=f"cancelled ({'source unknown' if cancel_source == 'unknown' else cancel_source})",
                event_type="session_cancelled",
            )
        except Exception:
            _d().logger.debug("Could not locate active provider process for run cancellation", exc_info=True)
        db.commit()
    if active_execution_info:
        try:
            from distr.core.project_cli_backends.registry import terminate_backend_process

            terminate_backend_process(
                active_execution_info["project_id"],
                active_execution_info["backend_id"],
                board_id=active_execution_info["board_id"],
                execution_id=int(_run_id),
                execution_kind="workflow",
            )
        except Exception:
            _d().logger.debug("Could not terminate provider process for cancelled run", exc_info=True)
    _d().increment_workflow_updated()
    _d().record_workflow_chat_event(
        _run_id,
        "cancelled",
        status="cancelled",
        summary="Workflow run cancelled.",
    )
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_cancelled",
            status="cancelled",
            workflow_id=_wf_id,
            run_id=_run_id,
            summary="Workflow run cancelled.",
        )
    except Exception:
        _d().logger.debug("Could not emit orchestrator workflow_run_cancelled event", exc_info=True)
    _d()._finalize_terminal_run(_run_id, _wf_id, "cancelled")
    return True


def cancel_step(step_id: int) -> bool:
    """Cancel a running step."""
    with _d().get_session() as db:
        step = db.query(AutoWorkflowStep).filter(
            AutoWorkflowStep.id == step_id,
        ).first()
        if not step:
            return False
        step.status = "cancelled"
        step.result = "Cancelled by user."
        db.commit()
    _d().increment_workflow_updated()
    return True


def _dispatch_workflow_step(run_id: int, step_id: int) -> Dict[str, Any]:
    os.environ["DECISIONS_WORKFLOW_RUN_ID"] = str(run_id)
    os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(step_id)
    _d()._update_workflow_thread_step(step_id)
    dispatcher = _d().StepDispatcher()
    return dispatcher.run_in_workflow(int(step_id), int(run_id))

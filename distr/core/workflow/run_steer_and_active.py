"""Workflow run harness steering and active-run queries extracted from service.py."""

from __future__ import annotations

import logging

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import List, Dict, Any, Optional
from distr.core.db import Chat, get_session
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import (
    AutoWorkflow,
    AutoWorkflowStep,
    AutoWorkflowVariable,
    AutoWorkflowRun,
    AutoWorkflowStepResult,
    DevelopmentWorkItem,
)
from distr.core.db.kanban import (
    KanbanBoard,
    KanbanTicket,
    KanbanTicketAuditEntry,
    ProjectExecutionEvent,
    ProjectExecutionSession,
)
from distr.core.db.projects import Project
from distr.gui.web.workflow_events import increment_workflow_updated


logger = logging.getLogger(__name__)

def apply_run_harness_steer(run_id: int, message: str, *, source: str = "workflow_ui",
                            expected_checkpoint: dict | None = None,
                            expected_workflow_id: int | None = None) -> dict[str, Any]:
    """Steer the active harness for a workflow run without restarting the step."""
    from distr.core.workflow.service import _enrich_run_record, _run_is_steerable, _safe_json_loads
    import time

    instruction = str(message or "").strip()
    if not instruction:
        return {"error": "Steer message is required", "status_code": 400}
    steer_source = (source or "workflow_ui").strip() or "workflow_ui"
    from distr.core.workflow.control_policy import classify_steering
    from distr.core.workflow.interactions import CheckpointScopeChanged, _checkpoint_scope, guard_workflow_checkpoint

    steering_decision = classify_steering(instruction)
    plan_revision: dict[str, Any] | None = None

    with get_session() as db:
        if expected_checkpoint is None and db.get_bind().dialect.name=='sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        try:
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        except CheckpointScopeChanged as exc:
            return {'error':str(exc),'status_code':409}
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run or (expected_workflow_id is not None and run.workflow_id != expected_workflow_id):
            return {"error": "Run not found", "status_code": 404}
        if run.status not in ("running", "waiting"):
            return {"error": "Run is not active", "status_code": 409}

        run_data = _safe_json_loads(run.run_data) or {}
        if not _run_is_steerable(run, run_data):
            return {"error": "This run does not accept mid-flight steering right now", "status_code": 409}

        enriched = _enrich_run_record(db, run, run_data)
        route = run_data.get("execution_route") if isinstance(run_data.get("execution_route"), dict) else {}
        backend_id = str(route.get("backend") or "pi")
        project_id = enriched.get("project_id")
        project = (
            db.query(Project).filter(Project.id == int(project_id)).first()
            if project_id
            else None
        )

        project_folder=getattr(project,'folder_location',None) if project else None
        try:
            original_scope=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
        except ValueError as exc:
            return {'error':str(exc),'status_code':409}

    # Deliver only to the captured worker scope, with no database lock held.
    from distr.core.project_cli_backends.harness import steer_harness
    steer_result=steer_harness(message=instruction,backend_id=backend_id,
        project_id=int(project_id) if project_id else None,project_folder=project_folder,run_id=int(run_id))
    if not steer_result.get('success'):
        return {'error':steer_result.get('error') or 'Steer failed','status_code':409}

    updated_scope=None
    with get_session() as db:
        try:
            guard_workflow_checkpoint(db,run_id,original_scope)
        except CheckpointScopeChanged:
            return {'error':'The work scope changed during steering. Review the original worker before continuing.','status_code':409}
        run=db.get(AutoWorkflowRun,int(run_id))
        run_data=_safe_json_loads(run.run_data) or {}

        steer_entry = {
            "message": instruction[:4000],
            "ts": time.time(),
            "backend_id": steer_result.get("backend_id") or backend_id,
            "delivered": bool(steer_result.get("delivered")),
            "method": steer_result.get("method") or "queued",
            "source": steer_source,
            "human_intervention_state": "steer_delivered" if steer_result.get("delivered") else "steer_queued",
        }
        history = run_data.get("pending_harness_steers") or []
        if not isinstance(history, list):
            history = []
        history.append(steer_entry)
        run_data["pending_harness_steers"] = history[-20:]
        run_data["last_harness_steer"] = steer_entry
        run_data["human_intervention_state"] = steer_entry["human_intervention_state"]
        run_data["next_action"] = "worker_continue"
        plan = run_data.get("coordination_plan") if isinstance(run_data.get("coordination_plan"), dict) else {}
        if plan:
            from distr.core.workflow.coordination_plan import apply_steering_to_plan, coordination_plan_routes

            revised_plan, plan_revision = apply_steering_to_plan(
                plan,
                current_step_id=run.current_step_id,
                message=instruction,
                impact=steering_decision.impact,
                route_preference=steering_decision.route_preference,
            )
            run_data["coordination_plan"] = revised_plan
            step_routes, role_routes = coordination_plan_routes(revised_plan)
            run_data["step_routes"] = step_routes
            run_data["step_role_routes"] = role_routes
        latest_handoff = run_data.get("latest_backend_handoff") if isinstance(run_data.get("latest_backend_handoff"), dict) else {}
        if latest_handoff:
            latest_handoff["human_intervention"] = {
                **(latest_handoff.get("human_intervention") if isinstance(latest_handoff.get("human_intervention"), dict) else {}),
                "state": steer_entry["human_intervention_state"],
                "latest_message": instruction[:4000],
            }
            run_data["latest_backend_handoff"] = latest_handoff
        was_waiting = (run.status == "waiting")
        if was_waiting:
            run.status = "running"
            run_data.pop("waiting_kind", None)
            run_data.pop("waiting_prompt", None)
        run.run_data = json.dumps(run_data)
        if expected_checkpoint is not None:
            db.flush()
            updated_scope=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
        db.commit()

        step_id = run.current_step_id
        workflow_id = run.workflow_id
        ticket_id = run.ticket_id
        board_id = run.board_id
        execution_session_id = run_data.get("execution_session_id")

    try:
        from distr.core.kanban.project_execution import append_execution_event

        append_execution_event(
            int(execution_session_id) if execution_session_id else None,
            "harness_steer",
            status="delivered" if steer_result.get("delivered") else "queued",
            message=instruction[:2000],
            payload={
                "backend_id": steer_result.get("backend_id") or backend_id,
                "method": steer_result.get("method"),
                "delivered": bool(steer_result.get("delivered")),
                "source": steer_source,
            },
        )
    except Exception:
        logger.debug("Could not append harness steer execution event", exc_info=True)

    try:
        from distr.core.orchestrator import emit_event

        emit_event(
            source="orchestrator",
            event_type="harness_steer",
            status="delivered" if steer_result.get("delivered") else "queued",
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            project_id=int(project_id) if project_id else None,
            execution_session_id=int(execution_session_id) if execution_session_id else None,
            summary=instruction[:240],
            payload=steer_entry,
        )
        if plan_revision:
            emit_event(
                source="orchestrator",
                event_type="coordination_plan_revised",
                status="revised",
                workflow_id=workflow_id,
                run_id=run_id,
                step_id=step_id,
                ticket_id=ticket_id,
                board_id=board_id,
                project_id=int(project_id) if project_id else None,
                summary=f"Active run plan revised: {steering_decision.reason}",
                payload={"revision": plan_revision},
            )
    except Exception:
        logger.debug("Could not emit harness_steer event", exc_info=True)

    try:
        from distr.core.workflow.steering_memory import record_run_steering_feedback

        record_run_steering_feedback(
            run_id=run_id,
            message=instruction,
            workflow_id=workflow_id,
            board_id=board_id,
            ticket_id=ticket_id,
            project_id=int(project_id) if project_id else None,
            source=steer_source,
            event_type="user_steer",
        )
    except Exception:
        logger.debug("Could not record harness steer in steering log", exc_info=True)

    increment_workflow_updated()
    if was_waiting and step_id is not None:
        try:
            from distr.core.workflow.dispatcher import StepDispatcher
            StepDispatcher().run_in_workflow(int(step_id), int(run_id))
        except Exception:
            logger.debug("Could not re-dispatch waiting run %s after steer", run_id, exc_info=True)

    return {
        "success": True,
        "run_id": run_id,
        "delivered": bool(steer_result.get("delivered")),
        "method": steer_result.get("method"),
        "backend_id": steer_result.get("backend_id") or backend_id,
        "steer": steer_entry,
        "steering_impact": steering_decision.impact,
        "coordination_plan_revision": plan_revision or {},
        **({'_checkpoint_scope':updated_scope} if updated_scope is not None else {}),
    }


def get_run_history(workflow_id: int, limit: int = 10, chat_id: Optional[int] = None) -> List[Dict[str, Any]]:
    from distr.core.workflow.service import _compact_correction_attempt_for_api, _compact_result_packet_for_api, _enrich_run_record, _safe_json_loads
    with get_session() as db:
        query = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.workflow_id == workflow_id)
        if chat_id is not None:
            query = query.filter(AutoWorkflowRun.chat_id == chat_id)
        rows = query.order_by(AutoWorkflowRun.started_at.desc(), AutoWorkflowRun.id.desc()).limit(limit).all()
        run_ids = [r.id for r in rows if r.id is not None]
        corrections_by_run: Dict[int, List[Dict[str, Any]]] = {}
        if run_ids:
            try:
                from distr.core.orchestrator import list_correction_attempts

                for attempt in list_correction_attempts(workflow_id=workflow_id, limit=500):
                    run_id = attempt.get("run_id")
                    if run_id in run_ids:
                        corrections_by_run.setdefault(int(run_id), []).append(
                            _compact_correction_attempt_for_api(attempt)
                        )
            except Exception:
                corrections_by_run = {}
        out = []
        for r in rows:
            run_data = _safe_json_loads(r.run_data) or {}
            enriched = _enrich_run_record(db, r, run_data)
            out.append({
                "id": r.id,
                "workflow_id": r.workflow_id,
                "chat_id": r.chat_id,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "completed_at": r.completed_at.isoformat() if r.completed_at else None,
                "status": r.status,
                "current_step_id": r.current_step_id,
                **enriched,
                "phase": run_data.get("phase"),
                "latest_context_telemetry": run_data.get("latest_context_telemetry") or {},
                "result_packet": _compact_result_packet_for_api(run_data.get("result_packet")),
                "correction_attempts": corrections_by_run.get(int(r.id), [])[-5:],
            })
        return out


def get_active_runs(limit: int = 50, workflow_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """Return one projection of workflow and direct Development executions."""
    from distr.core.workflow.service import _enrich_run_record, _run_blueprint_snapshot, _run_loop_visibility, _safe_json_loads, _workflow_step_visibility_context
    with get_session() as db:
        query = (
            db.query(AutoWorkflowRun)
            .filter(AutoWorkflowRun.status.in_(["running", "waiting"]))
            .order_by(AutoWorkflowRun.started_at.desc())
        )
        if workflow_id is not None:
            query = query.filter(AutoWorkflowRun.workflow_id == workflow_id)
        rows = query.all()

        workflow_ids = {r.workflow_id for r in rows if r.workflow_id is not None}
        step_ids = {r.current_step_id for r in rows if r.current_step_id is not None}
        ticket_ids = {r.ticket_id for r in rows if r.ticket_id is not None}

        workflow_name_by_id = {}
        if workflow_ids:
            workflow_rows = db.query(AutoWorkflow.id, AutoWorkflow.name).filter(AutoWorkflow.id.in_(workflow_ids)).all()
            workflow_name_by_id = {wid: name for wid, name in workflow_rows}

        step_by_id = {}
        if step_ids:
            step_rows = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id.in_(step_ids)).all()
            step_by_id = {step.id: step for step in step_rows}

        ticket_title_by_id = {}
        ticket_board_by_id = {}
        if ticket_ids:
            ticket_rows = db.query(KanbanTicket).filter(KanbanTicket.id.in_(ticket_ids)).all()
            ticket_title_by_id = {ticket.id: ticket.title for ticket in ticket_rows}
            ticket_board_by_id = {
                ticket.id: int(ticket.lane.board_id)
                for ticket in ticket_rows
                if ticket.lane is not None and ticket.lane.board_id is not None
            }

        run_ids = {int(r.id) for r in rows if r.id is not None}
        recent_steps_by_run: Dict[int, List[str]] = {}
        recent_tools_by_run: Dict[int, List[str]] = {}
        recent_context_by_run: Dict[int, List[str]] = {}
        latest_activity_by_run: Dict[int, Dict[str, Any]] = {}
        recent_activity_by_run: Dict[int, List[Dict[str, Any]]] = {}
        latest_heartbeat_by_run: Dict[int, Dict[str, Any]] = {}
        latest_heartbeat_at_by_run: Dict[int, Any] = {}
        if run_ids:
            recent_rows = (
                db.query(AutoWorkflowStepResult, AutoWorkflowStep)
                .join(AutoWorkflowStep, AutoWorkflowStep.id == AutoWorkflowStepResult.step_id)
                .filter(AutoWorkflowStepResult.run_id.in_(run_ids))
                .order_by(AutoWorkflowStepResult.created_at.desc(), AutoWorkflowStepResult.id.desc())
                .limit(max(20, len(run_ids) * 6))
                .all()
            )
            for result_row, step_row in recent_rows:
                rid = int(result_row.run_id or 0)
                if not rid:
                    continue
                bucket = recent_steps_by_run.setdefault(rid, [])
                name = (step_row.name if step_row else "") or f"Step {result_row.step_id}"
                if name not in bucket:
                    bucket.append(name)
                if step_row:
                    step_config = _safe_json_loads(step_row.config)
                    if isinstance(step_config, dict):
                        from distr.core.workflow.tools import normalize_tool_list

                        tools_bucket = recent_tools_by_run.setdefault(rid, [])
                        for tool_name in normalize_tool_list(step_config.get("tools") if isinstance(step_config.get("tools"), list) else []):
                            if tool_name not in tools_bucket:
                                tools_bucket.append(tool_name)
                        context_bucket = recent_context_by_run.setdefault(rid, [])
                        context_names = step_config.get("context") if isinstance(step_config.get("context"), list) else []
                        for context_name in context_names:
                            value = str(context_name or "").strip()
                            if value and value not in context_bucket:
                                context_bucket.append(value)
            activity_rows = (
                db.query(ProjectExecutionEvent, ProjectExecutionSession)
                .join(ProjectExecutionSession, ProjectExecutionSession.id == ProjectExecutionEvent.session_id)
                .filter(ProjectExecutionSession.run_id.in_(run_ids))
                .order_by(ProjectExecutionEvent.created_at.desc(), ProjectExecutionEvent.id.desc())
                .limit(max(100, len(run_ids) * 30))
                .all()
            )
            from distr.core.kanban.project_execution import execution_activity_message

            for event_row, session_row in activity_rows:
                rid = int(session_row.run_id or 0)
                if not rid:
                    continue
                activity = {
                    "event_type": event_row.event_type or "event",
                    "status": event_row.status or "",
                    "message": execution_activity_message(
                        event_row.message or "", event_row.status or "", session_row.error or "",
                        provider=session_row.route_backend or "",
                        model=session_row.selected_model or "",
                    ),
                    "error": session_row.error or "",
                    "at": event_row.created_at.isoformat() if event_row.created_at else None,
                    "backend": session_row.route_backend or "",
                    "model": session_row.selected_model or "",
                    "complexity": session_row.complexity or "",
                    "selection_reason": session_row.selection_reason or "",
                    "step_id": session_row.step_id,
                    "run_id": session_row.run_id,
                }
                latest_activity_by_run.setdefault(rid, activity)
                activity_bucket = recent_activity_by_run.setdefault(rid, [])
                if len(activity_bucket) < 8:
                    activity_bucket.append(activity)
                if event_row.event_type == "heartbeat":
                    latest_heartbeat_by_run.setdefault(rid, activity)
                    latest_heartbeat_at_by_run.setdefault(rid, event_row.created_at)

        now = utc_now_naive()
        results = []
        for r in rows:
            run_data = _safe_json_loads(r.run_data) or {}
            from distr.core.workflow.checkpoint_gate import presented_checkpoint_status, repair_run_checkpoint_waiting

            run_data = repair_run_checkpoint_waiting(r, run_data)
            presented_status = presented_checkpoint_status(r.status, run_data)
            enriched = _enrich_run_record(db, r, run_data)
            step = step_by_id.get(r.current_step_id)
            started_at_iso = r.started_at.isoformat() if r.started_at else None
            elapsed_seconds = int((now - r.started_at).total_seconds()) if r.started_at else 0
            heartbeat = dict(latest_heartbeat_by_run.get(int(r.id), {}))
            heartbeat_at = latest_heartbeat_at_by_run.get(int(r.id))
            heartbeat_age_seconds = (
                max(0, int((now - heartbeat_at).total_seconds())) if heartbeat_at else None
            )
            if heartbeat_age_seconds is not None:
                heartbeat["age_seconds"] = heartbeat_age_seconds
            if presented_status == "waiting":
                activity_state = "waiting_for_user"
            elif heartbeat_age_seconds is None:
                activity_state = "starting" if elapsed_seconds <= 30 else "no_heartbeat"
            elif heartbeat_age_seconds <= 30:
                activity_state = "active"
            elif heartbeat_age_seconds <= 90:
                activity_state = "delayed"
            else:
                activity_state = "stale"
            if enriched.get("stalled"):
                activity_state = "stalled"
            results.append({
                "id": r.id,
                "execution_kind": "workflow",
                "workflow_id": r.workflow_id,
                "chat_id": r.chat_id,
                "workflow_name": workflow_name_by_id.get(r.workflow_id),
                "status": presented_status or r.status,
                "started_at": started_at_iso,
                "elapsed_seconds": elapsed_seconds,
                "current_step_id": r.current_step_id,
                "current_step_name": step.name if step else None,
                **enriched,
                **_run_loop_visibility(run_data),
                **_workflow_step_visibility_context(step),
                "ticket_title": run_data.get("ticket_title") or ticket_title_by_id.get(r.ticket_id),
                "phase": run_data.get("phase"),
                "waiting_kind": run_data.get("waiting_kind") or "",
                "last_checkpoint_gate": run_data.get("last_checkpoint_gate") or "",
                "pending_first_step_id": run_data.get("pending_first_step_id"),
                "pending_next_step_id": run_data.get("pending_next_step_id"),
                "approval_decision": run_data.get("approval_decision") or None,
                "auto_queued_from_run_id": run_data.get("auto_queued_from_run_id"),
                "recent_step_names": recent_steps_by_run.get(int(r.id), []),
                "recent_step_tools": recent_tools_by_run.get(int(r.id), []),
                "recent_step_context": recent_context_by_run.get(int(r.id), []),
                "last_activity": latest_activity_by_run.get(int(r.id), {}),
                "recent_activity": recent_activity_by_run.get(int(r.id), []),
                "last_heartbeat": heartbeat,
                "heartbeat_age_seconds": heartbeat_age_seconds,
                "activity_state": activity_state,
                "latest_context_telemetry": run_data.get("latest_context_telemetry") or {},
                "blueprint": _run_blueprint_snapshot(run_data),
                "open_url": f"/development/threads/{int(r.chat_id)}/" if r.chat_id else f"/development/workflows/?run={int(r.id)}",
                "related_ticket_url": (
                    f"/development/boards/decisions/{ticket_board_by_id[int(r.ticket_id)]}/kanban/?ticket_id={int(r.ticket_id)}"
                    if r.ticket_id and int(r.ticket_id) in ticket_board_by_id
                    else None
                ),
                "cancellation_target": {
                    "kind": "workflow",
                    "url": f"/api/workflows/{int(r.workflow_id)}/cancel-run/{int(r.id)}",
                },
            })

        workflow_chat_ids = {int(r.chat_id) for r in rows if r.chat_id is not None}
        direct_query = db.query(DevelopmentWorkItem, Chat).join(Chat, Chat.id == DevelopmentWorkItem.chat_id)
        if workflow_id is not None:
            direct_query = direct_query.filter(DevelopmentWorkItem.workflow_id == workflow_id)
        direct_rows = direct_query.order_by(Chat.modified_date.desc()).all()
        active_direct_statuses = {"initializing", "queued", "running", "waiting", "paused"}
        for work_item, chat in direct_rows:
            if int(chat.id) in workflow_chat_ids:
                continue
            params = _safe_json_loads(chat.params)
            development = params.get("development") if isinstance(params, dict) else {}
            execution = development.get("execution") if isinstance(development, dict) else {}
            execution = execution if isinstance(execution, dict) else {}
            status = str(execution.get("status") or "").strip().lower()
            if status not in active_direct_statuses:
                continue

            ticket = db.get(KanbanTicket, work_item.local_ticket_id) if work_item.local_ticket_id else None
            board = ticket.lane.board if ticket and ticket.lane and ticket.lane.board else None
            if board is None and str(work_item.board_provider or "") == "decisions":
                try:
                    board = db.get(KanbanBoard, int(work_item.board_key or 0))
                except (TypeError, ValueError):
                    board = None
            project_id = work_item.project_id or chat.project_id or (ticket.linked_project_id if ticket else None)
            project = db.get(Project, int(project_id)) if project_id else None
            started_at = execution.get("started_at") or (chat.modified_date.isoformat() if chat.modified_date else None)
            from distr.core.workflow.run_health import run_health
            try:
                started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
                if started.tzinfo:
                    started = started.astimezone(timezone.utc).replace(tzinfo=None)
            except (TypeError, ValueError):
                started = chat.modified_date
            session_row = db.get(ProjectExecutionSession, execution["execution_session_id"]) if execution.get("execution_session_id") else None
            health = run_health(db, SimpleNamespace(id=None, current_step_id=None, started_at=started,
                                status=status, ticket_id=work_item.local_ticket_id),
                                {**execution, "project_name": project.name if project else "",
                                 "ticket_title": work_item.ticket_title or chat.title}, execution=session_row)
            results.append({
                "id": f"development:{int(chat.id)}:{execution.get('job_id') or execution.get('execution_session_id') or 'active'}",
                "execution_kind": "development",
                "workflow_id": work_item.workflow_id,
                "workflow_name": None,
                "chat_id": int(chat.id),
                "status": status,
                "started_at": started_at,
                "current_step_id": None,
                "current_step_name": execution.get("activity_status") or execution.get("phase") or status,
                "board_id": int(board.id) if board else None,
                "board_name": board.name if board else work_item.board_key,
                "board_source": board.source if board else work_item.board_provider,
                "ticket_id": int(ticket.id) if ticket else work_item.local_ticket_id,
                "ticket_title": (ticket.title if ticket else None) or work_item.ticket_title or chat.title,
                "project_id": int(project_id) if project_id else None,
                "project_name": project.name if project else None,
                "source_type": work_item.source_type,
                "source_label": work_item.source_type,
                "activity_state": "waiting_for_user" if status == "waiting" else status,
                "waiting_kind": execution.get("waiting_kind") or ("response" if status == "waiting" else ""),
                "waiting_prompt": execution.get("waiting_prompt") or execution.get("summary") or "",
                "last_activity": {},
                "last_heartbeat": {},
                "open_url": f"/development/threads/{int(chat.id)}/",
                "related_ticket_url": (
                    f"/development/boards/decisions/{int(board.id)}/kanban/?ticket_id={int(ticket.id)}"
                    if ticket and board
                    else None
                ),
                "cancellation_target": {
                    "kind": "development",
                    "url": f"/api/workflows/studio/tasks/{int(chat.id)}/execution/stop",
                },
                **health,
                **({"activity_state": "stalled"} if health["stalled"] else {}),
            })
        results.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
        visible = results[:max(0, limit)]
        visible_ids = {item["id"] for item in visible}
        # Interrupted work must not disappear behind the normal active-list cap.
        return visible + [item for item in results if item["id"] not in visible_ids
                          and item.get("waiting_kind") == "restart_recovery"]

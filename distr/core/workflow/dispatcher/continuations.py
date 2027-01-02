"""Pre-execution approval, waiting step continuations, scope guards, and run completion."""
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional

from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.workflow.dispatcher._runtime import disp_mod as _d

def approve_pre_execution_step(
    run_id: int,
    step_id: int,
    *,
    response_text: str = "",
    expected_checkpoint: dict | None = None,
) -> Dict[str, Any]:
    """Approve a request-scoped gate and dispatch the held step exactly once."""
    with _d().get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(step_id)).first()
        if not run or not step:
            return {"error": "Run or step not found", "status_code": 404}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        from distr.core.workflow.checkpoint_gate import repair_run_checkpoint_waiting, run_is_waiting_for_approval

        if run_is_waiting_for_approval(run, run_data):
            run_data = repair_run_checkpoint_waiting(run, run_data)
        if (
            run.status != "waiting"
            or str(run_data.get("waiting_kind") or "") != "pre_execution_approval"
            or int(run.current_step_id or 0) != int(step_id)
        ):
            return {"error": "Pre-execution approval is no longer pending", "status_code": 409}
        approved = {int(value) for value in (run_data.get("approved_pre_execution_steps") or [])}
        approved.add(int(step_id))
        run_data["approved_pre_execution_steps"] = sorted(approved)
        run_data.pop("waiting_kind", None)
        run_data.pop("waiting_prompt", None)
        if response_text.strip():
            run_data["approval_response"] = response_text.strip()
        run.status = "running"
        step.status = "pending"
        run.run_data = json.dumps(run_data)
        db.commit()
    thread = threading.Thread(
        target=_d()._dispatch_workflow_step,
        args=(int(run_id), int(step_id)),
        name=f"workflow-approval-{run_id}-{step_id}",
        daemon=True,
    )
    thread.start()
    return {
        "success": True,
        "action": "dispatch_step",
        "queued": True,
        "run_id": int(run_id),
        "step_id": int(step_id),
    }


def _handle_run_briefing_response(
    run_id: int, optional_input: str, *, expected_checkpoint: dict | None = None, literal_feedback: bool = False,
    confirmation_source: str = "continue_api", confirmation_token: str = "",
    confirmation_resolver_id: str = "workflow_continue",
) -> Dict[str, Any]:
    from distr.core.workflow.run_briefing import (
        build_run_briefing_message,
        classify_human_workflow_response,
        enter_run_briefing_wait,
        gather_run_briefing_context,
    )

    action = "steer" if literal_feedback else classify_human_workflow_response(optional_input, waiting_kind="run_briefing")
    if action == "stop":
        _d().cancel_run(run_id,expected_checkpoint=expected_checkpoint, cancel_source="operator")
        return {"success": True, "action": "end_run", "status": "cancelled"}

    with _d().get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        first_step_id = int(run_data.get("pending_first_step_id") or run.current_step_id or 0)
        workflow_id = int(run.workflow_id)

    if action == "steer" and optional_input.strip():
        with _d().get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if run and run.run_data:
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                existing = (run_data.get("run_briefing_steering") or "").strip()
                merged = f"{existing}\n{optional_input.strip()}".strip() if existing else optional_input.strip()
                run_data["run_briefing_steering"] = merged[:2000]
                run.run_data = json.dumps(run_data)
                db.commit()
        try:
            from distr.core.workflow.steering_memory import record_run_steering_feedback

            record_run_steering_feedback(run_id=run_id,message=optional_input.strip(),source='workflow',
                                         event_type='run_briefing_steering',workflow_id=workflow_id)
        except Exception:
            _d().logger.debug('run briefing steering capture failed',exc_info=True)
        enter_run_briefing_wait(run_id, first_step_id,expected_checkpoint=expected_checkpoint)
        ctx = gather_run_briefing_context(run_id)
        message = build_run_briefing_message(ctx) if ctx else ""
        return {
            "success": True,
            "action": "waiting",
            "waiting_kind": "run_briefing",
            "message": message or "Updated the plan. Tell me when to begin.",
        }

    if not first_step_id:
        return {"error": "No first step configured for this run", "status_code": 409}

    try:
        from distr.core.workflow.interactions import confirm_run_briefing_and_mark_running

        confirmed = confirm_run_briefing_and_mark_running(
            run_id,
            source=confirmation_source or "continue_api",
            response_text=(optional_input or "").strip() or "confirmed",
            resolver_id=confirmation_resolver_id or "workflow_continue",
            token=confirmation_token or "",
            expected_checkpoint=expected_checkpoint,
        )
    except Exception as exc:
        _d().logger.warning("Could not record run_briefing confirmation for run %s", run_id, exc_info=True)
        return {
            "error": f"Start approval could not be recorded: {exc}",
            "status_code": 409,
        }
    if confirmed.get("error"):
        return confirmed
    if confirmed.get("already_started"):
        return {
            "success": True,
            "action": "next_step",
            "step_id": int(confirmed.get("step_id") or first_step_id),
            "deduped": True,
        }
    first_step_id = int(confirmed.get("step_id") or first_step_id)
    workflow_id = int(confirmed.get("workflow_id") or workflow_id)

    os.environ["DECISIONS_WORKFLOW_ID"] = str(workflow_id)
    _d().record_workflow_chat_event(
        run_id,
        "resumed",
        status="running",
        step_id=first_step_id,
        summary="Run confirmed. Starting first step.",
    )
    dispatch_result = _d()._dispatch_workflow_step(run_id, first_step_id)
    if "error" in dispatch_result:
        _d().complete_run(run_id, "failed")
        return dispatch_result
    return {
        "success": True,
        "action": "next_step",
        "step_id": first_step_id,
        "dispatch": dispatch_result,
    }


def _handle_step_review_response(
    run_id: int, optional_input: str, *, expected_checkpoint: dict | None = None, literal_feedback: bool = False,
) -> Dict[str, Any]:
    from distr.core.workflow.run_briefing import classify_human_workflow_response
    from distr.core.workflow.router import StepRouter

    action = "steer" if literal_feedback else classify_human_workflow_response(optional_input, waiting_kind="step_review")
    if action == "stop":
        _d().cancel_run(run_id,expected_checkpoint=expected_checkpoint, cancel_source="operator")
        return {"success": True, "action": "end_run", "status": "cancelled"}

    with _d().get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        step = db.query(AutoWorkflowStep).filter(
            AutoWorkflowStep.id == int(run.current_step_id or 0),
        ).first()
        if not step:
            return {"error": "No waiting step found", "status_code": 409}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        next_step_id = int(run_data.get("pending_next_step_id") or 0)
        step_id = int(step.id)
        stored_result = str(run_data.get("step_review_result") or "")
        stored_passed = bool(run_data.get("step_review_passed", True))

    if action == "steer" and optional_input.strip():
        router = StepRouter()
        decision = router.resume_from_feedback(step_id, run_id, optional_input,expected_checkpoint=expected_checkpoint)
        action_name = (decision or {}).get("action")
        if action_name == "next_step" and decision.get("step_id"):
            try:
                dispatch_result = _d()._dispatch_workflow_step(run_id, int(decision["step_id"]))
                return {
                    "success": True,
                    "action": "next_step",
                    "step_id": int(decision["step_id"]),
                    "dispatch": dispatch_result,
                }
            except Exception as exc:
                _d().logger.error("step review steer dispatch failed: %s", exc, exc_info=True)
                return {"error": f"Failed to dispatch next step: {exc}", "status_code": 500}
        if action_name == "end_run":
            status = decision.get("status", "completed")
            _d().complete_run(run_id, status)
            return {"success": True, "action": "end_run", "status": status}
        return decision

    if not next_step_id:
        return {"error": "No pending next step found", "status_code": 409}

    with _d().get_session() as db:
        from distr.core.workflow.interactions import guard_workflow_checkpoint
        guard_workflow_checkpoint(db,run_id,expected_checkpoint)
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if run:
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            next_step = db.get(AutoWorkflowStep, next_step_id)
            if (run.status != "waiting" or run_data.get("waiting_kind") != "step_review"
                    or str(run_data.get("pending_next_step_id")) != str(next_step_id)
                    or next_step is None or next_step.workflow_id != run.workflow_id):
                return {"error": "The next workflow step no longer matches this review.", "status_code": 409}
            run.status = "running"
            run.current_step_id = next_step_id
            step_row = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
            if step_row and step_row.status == "waiting":
                step_row.status = "passed" if stored_passed else "failed"
            run_data.pop("waiting_kind", None)
            run_data.pop("pending_next_step_id", None)
            run_data.pop("step_review_text", None)
            run_data.pop("step_review_result", None)
            run_data.pop("step_review_passed", None)
            run.run_data = json.dumps(run_data)
            if run.ticket_id:
                # Work continues: the ticket goes back from QA to In Progress.
                try:
                    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

                    move_ticket_to_delivery_lane(db, int(run.ticket_id), "In Progress")
                except ValueError:
                    pass
            db.commit()

    _d().record_workflow_chat_event(
        run_id,
        "resumed",
        status="running",
        step_id=next_step_id,
        summary="Continuing to the next step.",
    )
    dispatch_result = _d()._dispatch_workflow_step(run_id, next_step_id)
    if "error" in dispatch_result:
        _d().complete_run(run_id, "failed")
        return dispatch_result
    return {
        "success": True,
        "action": "next_step",
        "step_id": next_step_id,
        "dispatch": dispatch_result,
    }


def resume_waiting_thread_reply(
    chat_id: int,
    message: str,
    *,
    ticket_id: int | None = None,
) -> Dict[str, Any] | None:
    """If a thread's linked workflow run is waiting on worker_needs_input, resume it with the reply."""
    clean = str(message or "").strip()
    if not clean:
        return None
    target_run_id: int | None = None
    expected_checkpoint: dict | None = None
    duplicate_run_id: int | None = None
    with _d().get_session() as db:
        from distr.core.workflow.interactions import _checkpoint_scope

        candidates = (
            db.query(AutoWorkflowRun)
            .filter(
                AutoWorkflowRun.status.in_(("waiting", "running")),
                AutoWorkflowRun.completed_at.is_(None),
            )
            .order_by(AutoWorkflowRun.id.desc())
            .all()
        )
        for run in candidates:
            matches_chat = run.chat_id is not None and int(run.chat_id) == int(chat_id)
            matches_ticket = (
                ticket_id is not None
                and run.ticket_id is not None
                and int(run.ticket_id) == int(ticket_id)
            )
            if not (matches_chat or matches_ticket):
                continue
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            if run.status == "waiting" and str(run_data.get("waiting_kind") or "").strip() == "worker_needs_input":
                target_run_id = int(run.id)
                try:
                    expected_checkpoint = _checkpoint_scope(db.connection(), int(run.id), require_waiting=False)
                except ValueError:
                    expected_checkpoint = None
                break
            if (
                run.status == "running"
                and str(run_data.get("human_intervention_state") or "").strip() == "answer_received"
                and str(run_data.get("worker_answer") or "").strip() == clean
            ):
                duplicate_run_id = int(run.id)
    if target_run_id is None:
        if duplicate_run_id is not None:
            return {
                "resumed": False,
                "duplicate": True,
                "run_id": duplicate_run_id,
                "status_code": 409,
                "error": "This worker question has already been answered.",
            }
        return None
    resumed = _d()._resume_worker_needs_input(
        target_run_id,
        clean,
        expected_checkpoint=expected_checkpoint,
    )
    if isinstance(resumed, dict) and resumed.get("error"):
        return {"resumed": False, "run_id": target_run_id, **resumed}
    return {
        "resumed": True,
        "run_id": target_run_id,
        "execution": resumed,
    }


def _resume_worker_needs_input(run_id: int, feedback: str, *, expected_checkpoint: dict | None = None) -> Dict[str, Any]:
    """Re-run the blocked step with human input instead of routing past it."""
    clean = (feedback or "").strip()
    with _d().get_session() as db:
        from distr.core.workflow.interactions import CheckpointScopeChanged, guard_workflow_checkpoint

        try:
            guard_workflow_checkpoint(db, run_id, expected_checkpoint)
        except CheckpointScopeChanged as exc:
            return {"error": str(exc), "duplicate": True, "status_code": 409}
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run or run.status != "waiting" or not run.current_step_id:
            return {"error": "No worker question is waiting", "status_code": 409}
        step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == int(run.current_step_id)).first()
        if not step:
            return {"error": "No waiting step found", "status_code": 409}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        if str(run_data.get("waiting_kind") or "").strip() != "worker_needs_input":
            return {"error": "This worker question has already been answered", "duplicate": True, "status_code": 409}
        step_id = int(step.id)
        workflow_id = run.workflow_id
        raw_ticket_id = getattr(run, "ticket_id", None)
        # Persisted run rows contain an integer or NULL here.  Keep terminal
        # finalization defensive at the boundary: proxy/mock/sentinel values
        # must never be interpreted as a real ticket and moved through lanes.
        ticket_id = (
            int(raw_ticket_id)
            if isinstance(raw_ticket_id, int) and not isinstance(raw_ticket_id, bool)
            else None
        )
        board_id = run.board_id
        project_id = run_data.get("project_id")
        question_text = str(run_data.get("worker_question") or run_data.get("waiting_prompt") or "").strip()
        history = list(run_data.get("worker_input_history") or [])
        history.append({
            "step_id": step_id,
            "question": question_text,
            "answer": clean,
            "answered_at": _d().utc_now_naive().isoformat(),
        })
        run_data["worker_input_history"] = history[-20:]
        run.status = "running"
        step.status = "queued"
        run_data["feedback"] = clean
        run_data["worker_answer"] = clean
        run_data.pop("waiting_kind", None)
        run_data.pop("worker_question", None)
        run_data.pop("waiting_prompt", None)
        run_data["human_intervention_state"] = "answer_received"
        run_data["next_action"] = "worker_continue"
        run.run_data = json.dumps(run_data)
        db.commit()

    if clean:
        try:
            from distr.core.workflow.steering_memory import record_run_steering_feedback

            record_run_steering_feedback(
                run_id=run_id,
                message=clean,
                source="workflow",
                event_type="worker_question_answered",
                workflow_id=workflow_id,
                step_id=step_id,
                board_id=board_id,
                ticket_id=ticket_id,
                project_id=int(project_id) if str(project_id or "").isdigit() else None,
                capture_standard=False,
            )
        except Exception:
            _d().logger.debug("Could not store worker answer", exc_info=True)
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_resumed",
            status="running",
            workflow_id=workflow_id,
            run_id=run_id,
            step_id=step_id,
            ticket_id=ticket_id,
            board_id=board_id,
            summary="The worker received the requested information and is retrying the step.",
            payload={"feedback": clean, "waiting_kind": "worker_needs_input"},
        )
    except Exception:
        _d().logger.debug("Could not emit worker-question resume event", exc_info=True)

    dispatch = _d().StepDispatcher().run_in_workflow(step_id, run_id)
    return {
        "success": True,
        "action": "retry_step",
        "step_id": step_id,
        "dispatch": dispatch,
    }


def restart_owner_block_reason(db, run, data) -> str:
    from distr.core.db import Chat
    from distr.core.db.kanban import KanbanTicket

    saved_project = data.get('project_id')
    if run.chat_id is not None and saved_project is not None:
        chat = db.get(Chat, run.chat_id)
        if chat is not None and chat.parent_id is not None:
            chat = db.get(Chat, chat.parent_id)
        if chat is None or str(chat.project_id) != str(saved_project):
            return 'The Development thread no longer belongs to the saved project. Review the original workflow scope.'
    if run.ticket_id is not None:
        recovery = data.get("restart_recovery")
        if isinstance(recovery, dict) and "unreadable_run_data" in recovery:
            return "The saved workflow scope could not be read. Review the run history."
        ticket = db.get(KanbanTicket, run.ticket_id)
        board = ticket.lane.board if ticket is not None and ticket.lane is not None else None
        project = (ticket.linked_project_id or board.default_project_id) if board is not None else None
        if (board is None or board.archived or (run.board_id is not None and board.id != run.board_id)
                or (project is not None and saved_project is not None and str(project) != str(saved_project))):
            return 'The workflow ticket no longer belongs to the saved board or project. Review the original workflow scope.'
    return ''


def restart_resume_block_reason(db, run, data) -> str:
    """Check whether replaying the saved step could repeat work or skip a decision."""
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.workflow.run_prompts import restart_recovery_attempts

    step = db.get(AutoWorkflowStep, run.current_step_id) if run.current_step_id else None
    if step is None or step.workflow_id != run.workflow_id:
        return "No valid saved step is available to resume."
    recovery = data.get("restart_recovery") or {}
    if restart_recovery_attempts(data, step.id) is None or "unreadable_run_data" in recovery:
        return "The saved recovery context is invalid. Review the run history."
    if recovery.get("decision_unconfirmed"):
        return "The previous checkpoint decision could not be confirmed. Review the run history."
    if data.get('pending_route_approval'):
        return 'The interrupted step was already waiting for route approval. Review the run history.'
    # A start approval (run_briefing) that was never confirmed must not be
    # skipped by restart recovery, even if the run row says running (for
    # example a run interrupted before its first step). Confirmed briefings
    # are recorded with resolved_action on their interaction.
    try:
        from sqlalchemy import text as _sql_text

        briefing_rows = db.execute(
            _sql_text(
                "SELECT resolved_action FROM workflow_interactions "
                "WHERE run_id=:run_id AND kind='run_briefing'"
            ),
            {"run_id": int(run.id)},
        ).fetchall()
    except Exception:
        briefing_rows = []
    if briefing_rows and not any(
        str(row[0] or "").strip().lower() in {"confirm", "approve", "continue"} for row in briefing_rows
    ):
        started_any = (
            db.query(ProjectExecutionSession.id)
            .filter(ProjectExecutionSession.run_id == run.id)
            .first()
        )
        if not started_any:
            return "The start approval (run briefing) was never confirmed. Review and confirm it before the run starts."
    if (recovery.get("interrupted_waiting_kind") not in (None, "", "restart_recovery")
            or data.get("human_intervention_state") == "needs_human_input"):
        return "The interrupted step was already waiting for a decision. Review the run history."
    wt_error = validate_restart_worktree(run, data)
    if wt_error:
        return wt_error
    started = (
        db.query(ProjectExecutionEvent.id)
        .join(ProjectExecutionSession)
        .filter(
            ProjectExecutionSession.run_id == run.id,
            ProjectExecutionSession.step_id == step.id,
            ProjectExecutionEvent.event_type == "executor_start",
        )
        .first()
    )
    if started and not _has_intact_isolated_worktree(data):
        return "The interrupted workflow worker already started. Inspect its effects before starting the step again."
    if step.action_type not in {"send_to_project_cli", "agent_instruction", "instruction", "agent", "llm"}:
        return "The saved action may have side effects. Review its effects before running it again."
    return ""


def _recorded_worktree_path(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    candidates = [
        data.get("worktree_path"),
        data.get("git_worktree_path"),
        data.get("ticket_worktree_path"),
    ]
    wt_obj = data.get("worktree")
    if isinstance(wt_obj, dict):
        candidates.append(wt_obj.get("path"))
    for raw in candidates:
        path = str(raw or "").strip()
        if path:
            return path
    return ""


def validate_restart_worktree(run: Any, data: dict) -> str:
    """Validate that any recorded isolated worktree still exists and belongs to this ticket."""
    import os

    if not isinstance(data, dict):
        return ""
    wt_path = _recorded_worktree_path(data)
    if wt_path and not os.path.isdir(wt_path):
        return (
            f"Saved worktree '{wt_path}' no longer exists on disk. "
            "Stop this run or recreate the worktree before resuming."
        )
    wt_ticket = data.get("worktree_ticket_id")
    if wt_ticket is not None and getattr(run, "ticket_id", None) is not None:
        try:
            if int(wt_ticket) != int(run.ticket_id):
                return (
                    f"Worktree mismatch: saved worktree belongs to ticket #{wt_ticket}, "
                    f"not ticket #{run.ticket_id}."
                )
        except (TypeError, ValueError):
            pass
    return ""


def _has_intact_isolated_worktree(data: dict) -> bool:
    """True when the run owns an isolated per-ticket worktree directory on disk."""
    import os

    path = _recorded_worktree_path(data)
    return bool(path and os.path.isdir(path))


def validate_continue_waiting_precheck(db, run) -> str | None:
    """Synchronously check whether a waiting run can actually resume before queuing /continue."""
    try:
        run_data = json.loads(run.run_data or "{}") or {}
    except Exception:
        run_data = {}
    if not isinstance(run_data, dict):
        run_data = {}
    if run_data.get("waiting_kind") != "restart_recovery":
        return None
    owner_reason = _d().restart_owner_block_reason(db, run, run_data)
    if owner_reason:
        return owner_reason
    resume_reason = _d().restart_resume_block_reason(db, run, run_data)
    if resume_reason:
        return resume_reason
    return None


def continue_waiting_step(
    run_id: int, optional_input: str = "", *, expected_checkpoint: dict | None = None, literal_feedback: bool = False,
    confirmation_source: str = "continue_api", confirmation_token: str = "",
    confirmation_resolver_id: str = "workflow_continue",
) -> Dict[str, Any]:
    """Resume a workflow run that is in 'waiting' status."""
    waiting_kind = ""
    queued = False
    with _d().get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        from distr.core.workflow.checkpoint_gate import repair_run_checkpoint_waiting, run_is_waiting_for_approval

        try:
            gate_preview = json.loads(run.run_data or "{}") if run.run_data else {}
        except Exception:
            gate_preview = {}
        if run_is_waiting_for_approval(run, gate_preview):
            repair_run_checkpoint_waiting(run, gate_preview)
            db.commit()
        if run.status != "waiting":
            return {"error": f"Run is not waiting (status: {run.status})", "status_code": 409}
        if run.run_data:
            try:
                resume_scope = json.loads(run.run_data or '{}')
                if not isinstance(resume_scope, dict):
                    raise ValueError('Invalid run context')
                waiting_kind = resume_scope.get('waiting_kind') or ''
                queued = resume_scope.get("source_type") == "workflow_queue"
            except Exception:
                return {'success':False, 'status':'waiting', 'status_code':409,
                        'error':'The paused workflow context is invalid. Review its ticket assignment before continuing.'}
            if resume_scope.get("approved_workflow_revision") or resume_scope.get("source_type") == "proactive_workflow_draft":
                failure = _d()._stop_approved_workflow_if_scope_changed(db, run, resume_scope)
                if failure:
                    return failure

    if queued:
        failure = _d()._recheck_queued_run_scope(run_id, accepting_result=True)
        if failure:
            return failure

    if waiting_kind == "run_briefing":
        return _d()._handle_run_briefing_response(
            run_id, optional_input, expected_checkpoint=expected_checkpoint, literal_feedback=literal_feedback,
            confirmation_source=confirmation_source, confirmation_token=confirmation_token,
            confirmation_resolver_id=confirmation_resolver_id,
        )
    if waiting_kind == 'plan_prerequisites':
        from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
        with _d().get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.get(AutoWorkflowRun, int(run_id))
            if run is None:
                return {'success':False, 'status':'waiting', 'error':'The paused workflow run no longer exists.'}
            try:
                scope = json.loads(run.run_data or '{}')
                if not isinstance(scope, dict):
                    raise ValueError('Invalid run context')
            except (ValueError, TypeError):
                return {'success':False, 'status':'waiting', 'waiting_kind':'plan_prerequisites',
                        'error':'The paused workflow context is invalid. Review its ticket assignment before continuing.'}
            try:
                require_plan_prerequisites(run.ticket_id, run_id=run.id, project_id=scope.get('project_id'),
                                           board_id=run.board_id, session=db)
            except PlanPrerequisiteError as exc:
                return {'success':False, 'status':'waiting', 'waiting_kind':'plan_prerequisites', 'error':str(exc)}
            step_id = run.current_step_id
            step = db.get(AutoWorkflowStep, step_id) if step_id else None
            if step is None:
                return {'success':False, 'status':'waiting', 'error':'The paused step no longer exists.'}
            run.status, step.status = 'running', 'queued'
            scope.pop('waiting_kind', None)
            scope.pop('waiting_prompt', None)
            run.run_data = json.dumps(scope)
            db.commit()
        return _d().StepDispatcher().run_in_workflow(int(step_id), int(run_id))
    if waiting_kind == "step_review":
        return _d()._handle_step_review_response(
            run_id, optional_input, expected_checkpoint=expected_checkpoint, literal_feedback=literal_feedback,
        )
    if waiting_kind == "worker_needs_input":
        return _d()._resume_worker_needs_input(run_id, optional_input,expected_checkpoint=expected_checkpoint)
    if waiting_kind == "approval" and literal_feedback:
        clean = (optional_input or "").strip()
        if not clean:
            return {"success": False, "status": "waiting", "status_code": 422, "error": "Feedback text is required."}

        with _d().get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint

            guard_workflow_checkpoint(db, run_id, expected_checkpoint)
            run = _d().lock_step_result_run(db, run_id)
            if not run or run.status != "waiting" or not run.current_step_id:
                return {"error": "No approval is waiting", "status_code": 409}
            step = db.get(AutoWorkflowStep, run.current_step_id)
            if not step:
                return {"error": "No waiting step found", "status_code": 409}
            try:
                run_data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                run_data = {}
            if not isinstance(run_data, dict) or run_data.get("waiting_kind") != "approval":
                return {"error": "The workflow checkpoint changed before it could resume", "status_code": 409}

            step_id = step.id
            run.status = "running"
            step.status = "queued"
            run_data["feedback"] = clean
            for key in ("waiting_kind", "waiting_prompt", "waiting_result", "waiting_passed"):
                run_data.pop(key, None)
            run.run_data = json.dumps(run_data)
            db.commit()

        summary = "Re-running the step with your feedback."
        _d().record_workflow_chat_event(run_id, "resumed", status="running", step_id=step_id, summary=summary)
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            emit_orchestration_event(
                source="workflow", event_type="workflow_step_feedback_received", status="running",
                run_id=run_id, step_id=step_id, summary=summary,
                payload={"feedback": clean, "waiting_kind": "approval"},
            )
        except Exception:
            _d().logger.debug("Could not emit approval feedback event", exc_info=True)

        dispatch = _d().StepDispatcher().run_in_workflow(step_id, run_id)
        return {"success": True, "action": "retry_step", "step_id": step_id, "dispatch": dispatch}
    if waiting_kind == "restart_recovery":
        clean = (optional_input or "").strip()
        if not literal_feedback and clean.lower() in {"stop", "cancel", "abort"}:
            if not _d().cancel_run(run_id, expected_checkpoint=expected_checkpoint, cancel_source="operator"):
                return {'error': 'The saved workflow scope changed. Review the run before stopping it.', 'status_code': 409}
            return {"success": True, "action": "end_run", "status": "cancelled"}
        with _d().get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            if expected_checkpoint is None and db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run or run.status != "waiting" or run.completed_at is not None:
                return {"error": "The saved step is no longer waiting to resume", "status_code": 409}
            try:
                run_data = json.loads(run.run_data or "{}") or {}
            except Exception:
                run_data = {}
            if run_data.get("waiting_kind") != "restart_recovery":
                return {"error": "The workflow checkpoint changed before it could resume", "status_code": 409}
            from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession

            if owner_reason := _d().restart_owner_block_reason(db, run, run_data):
                recovery = run_data.get('restart_recovery')
                if isinstance(recovery, dict) and recovery.pop('auto_resume_pending', None):
                    run.run_data = json.dumps(run_data)
                    db.commit()
                return {'error': owner_reason, 'status_code': 409}
            reason = _d().restart_resume_block_reason(db, run, run_data)
            if reason:
                recovery = run_data.get("restart_recovery")
                if not isinstance(recovery, dict):
                    return {"error": reason, "status_code": 409}
                recovery["blocked_reason"] = reason
                recovery.pop("auto_resume_pending", None)
                run_data["restart_recovery"] = recovery
                run_data["waiting_prompt"] = reason
                run.run_data = json.dumps(run_data)
                db.commit()
                return {"error": reason, "status_code": 409}
            step_id = int(run.current_step_id)
            step = db.get(AutoWorkflowStep, step_id)
            run.status = "running"
            step.status = "queued"
            if run.ticket_id:
                from distr.core.db.kanban import KanbanTicket
                ticket = db.get(KanbanTicket, run.ticket_id)
                if ticket:
                    ticket.workflow_status = "running"
            run_data.pop("waiting_kind", None)
            run_data.pop("waiting_prompt", None)
            from distr.core.workflow.dispatcher.recovery import prepare_restart_session_strategy

            prepare_restart_session_strategy(db, run, run_data)
            next_gen = int(run_data.get("recovery_generation") or 0) + 1
            run_data["recovery_generation"] = next_gen
            run_data["active_attempt_fence"] = f"run:{int(run.id)}:step:{int(step_id)}:gen:{next_gen}"
            recovery = dict(run_data.get("restart_recovery") or {})
            recovery.update({"available": False, "resumed": True, "generation": next_gen})
            recovery.pop("auto_resume_pending", None)
            run_data["restart_recovery"] = recovery
            if clean:
                run_data["feedback"] = clean[:2000]
            run.run_data = json.dumps(run_data)
            # The provider process represented by a pre-restart session no
            # longer exists.  Close that durable row before the retry creates
            # a fresh session, otherwise Mission Control shows a ghost worker
            # waiting forever alongside the recovered work.
            interrupted = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.run_id == int(run_id))
                .filter(ProjectExecutionSession.status.in_(["queued", "running", "waiting"]))
                .all()
            )
            completed_at = _d().utc_now_naive()
            for execution in interrupted:
                execution.status = "cancelled"
                execution.error = "Superseded by the resumed restart-recovery attempt."
                execution.updated_at = completed_at
                execution.completed_at = completed_at
                db.add(ProjectExecutionEvent(
                    session_id=int(execution.id),
                    event_type="restart_recovery_resumed",
                    status="cancelled",
                    message=execution.error,
                    payload=json.dumps({"run_id": int(run_id), "step_id": int(step_id)}),
                ))
            db.commit()
        _d().record_workflow_chat_event(
            run_id,
            "resumed",
            status="running",
            step_id=step_id,
            summary="Recovered the saved step after restart.",
        )
        return {
            "success": True,
            "action": "retry_step",
            "step_id": step_id,
            "dispatch": _d()._dispatch_workflow_step(int(run_id), step_id),
        }
    if waiting_kind == "control_interrupt":
        clean = (optional_input or "").strip()
        lowered = clean.lower()
        resume_completed_step = False
        if not literal_feedback and (lowered in {"stop", "cancel", "abort"} or lowered.startswith("stop ")):
            _d().cancel_run(run_id,expected_checkpoint=expected_checkpoint, cancel_source="operator")
            return {"success": True, "action": "end_run", "status": "cancelled"}
        if not literal_feedback and any(
            token in lowered for token in ("change worker", "swap model", "use cursor", "use codex", "use claude")
        ):
            try:
                from distr.core.workflow.service import apply_run_harness_steer

                steer=apply_run_harness_steer(run_id,clean or 'Change worker for the remaining steps',
                    source='control_interrupt',expected_checkpoint=expected_checkpoint)
                if steer.get('error') or steer.get('success') is False:return steer
                if expected_checkpoint is not None:
                    expected_checkpoint=steer.get('_checkpoint_scope',expected_checkpoint)
            except Exception as exc:
                _d().logger.debug("control interrupt steer failed", exc_info=True)
                return {'success':False,'error':str(exc) or 'The worker change could not be applied.','status_code':409}
        with _d().get_session() as db:
            from distr.core.workflow.interactions import guard_workflow_checkpoint
            guard_workflow_checkpoint(db,run_id,expected_checkpoint)
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if run and run.run_data:
                try:
                    run_data = json.loads(run.run_data or "{}") or {}
                except Exception:
                    run_data = {}
                if run.status != "waiting" or run_data.get("waiting_kind") != "control_interrupt":
                    return {"error": "This checkpoint is no longer waiting", "status_code": 409}
                budget = dict(run_data.get("power_budget") or {})
                if budget:
                    # Legacy waiting runs may still carry exhausted flags; clear
                    # them and proceed. Budget no longer gates continuation.
                    budget["exhausted"] = False
                    run_data["power_budget"] = budget
                    run_data.pop("power_budget_pending", None)
                    completed = run_data.pop("power_budget_step_result", {})
                    if completed.get("step_id") == run.current_step_id:
                        run_data["waiting_result"] = completed.get("result") or ""
                        run_data["waiting_passed"] = bool(completed.get("passed"))
                        resume_completed_step = True
                run_data.pop("waiting_kind", None)
                run_data.pop("waiting_prompt", None)
                run_data.pop("interrupt_context", None)
                run_data["human_intervention_state"] = "answer_received"
                run_data["next_action"] = "worker_continue"
                run_data["consecutive_step_failures"] = 0
                run_data.pop("validation_stalled_step_id", None)
                run_data.pop("validation_stall_count", None)
                if clean:
                    run_data["feedback"] = clean[:2000]
                run.status = "waiting" if resume_completed_step else "running"
                run.run_data = json.dumps(run_data)
                db.flush()
                if expected_checkpoint is not None:
                    from distr.core.workflow.interactions import _checkpoint_scope
                    expected_checkpoint=_checkpoint_scope(db.connection(),int(run_id),require_waiting=False)
                step = db.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == run.current_step_id).first()
                if step:
                    step.status = "waiting" if resume_completed_step else "pending"
                db.commit()
                step_id = int(run.current_step_id or 0)
            else:
                return {"error": "Run not found", "status_code": 404}
        if step_id and not resume_completed_step:
            return {
                "success": True,
                "action": "dispatch_step",
                **_d()._dispatch_workflow_step(int(run_id), int(step_id)),
            }
        if not step_id:
            return {"error": "No step to resume", "status_code": 409}

    from distr.core.workflow.router import StepRouter

    with _d().get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return {"error": "Run not found", "status_code": 404}
        step = db.query(AutoWorkflowStep).filter(
            AutoWorkflowStep.id == run.current_step_id,
        ).first()
        if not step or run.status != "waiting":
            return {"error": "No waiting step found", "status_code": 409}
        step_id = step.id

    router = StepRouter()
    decision = router.resume_from_feedback(step_id, run_id, optional_input,expected_checkpoint=expected_checkpoint)
    if decision.get("action") == "ignore":
        return {"success": False, "ignored": True, "status": decision.get("status")}
    _d().record_workflow_chat_event(
        run_id,
        "resumed",
        status="running",
        step_id=step_id,
        summary="Workflow resumed with user input." if optional_input else "Workflow resumed.",
    )
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_resumed",
            status="running",
            run_id=run_id,
            step_id=step_id,
            summary="Workflow resumed with user input." if optional_input else "Workflow resumed.",
            payload={"feedback": optional_input or ""},
        )
    except Exception:
        _d().logger.debug("Could not emit orchestrator workflow_run_resumed event", exc_info=True)

    if waiting_kind == "approval" and not literal_feedback:
        try:
            from distr.core.orchestration_events import emit_orchestration_event

            with _d().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            emit_orchestration_event(
                source="approval",
                event_type="route_approval_granted",
                status="granted",
                run_id=run_id,
                step_id=step_id,
                workflow_id=getattr(run, "workflow_id", None) if run else None,
                ticket_id=getattr(run, "ticket_id", None) if run else None,
                board_id=getattr(run, "board_id", None) if run else None,
                summary=f"Step #{step_id} approved; workflow resumed.",
                payload={"feedback": optional_input or ""},
            )
        except Exception:
            _d().logger.debug("Could not emit approval_granted event", exc_info=True)
    if optional_input and optional_input.strip():
        try:
            from distr.core.orchestration_events import emit_orchestration_event
            from distr.core.workflow.steering_memory import record_run_steering_feedback

            with _d().get_session() as db:
                run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            board_id = getattr(run, "board_id", None) if run else None
            workflow_id = getattr(run, "workflow_id", None) if run else None
            ticket_id = getattr(run, "ticket_id", None) if run else None
            project_id = None
            if run and run.run_data:
                try:
                    project_id = (json.loads(run.run_data or "{}") or {}).get("project_id")
                except Exception:
                    project_id = None
            event_type = "ide_iteration_completed" if waiting_kind == "ide_handoff" else "user_continuation"
            emit_orchestration_event(
                source="ide" if waiting_kind == "ide_handoff" else "workflow",
                event_type=event_type,
                status="completed",
                run_id=run_id,
                step_id=step_id,
                workflow_id=workflow_id,
                ticket_id=ticket_id,
                board_id=board_id,
                summary=(optional_input or "")[:500],
                payload={"feedback": optional_input or "", "waiting_kind": waiting_kind},
            )
            record_run_steering_feedback(
                run_id=run_id,
                message=optional_input.strip(),
                source="ide" if waiting_kind == "ide_handoff" else "workflow",
                event_type=event_type,
                workflow_id=workflow_id,
                step_id=step_id,
                board_id=board_id,
                ticket_id=ticket_id,
                project_id=int(project_id) if str(project_id or "").isdigit() else None,
                rule_type="ide_iteration" if waiting_kind == "ide_handoff" else "workflow_steering",
            )
        except Exception:
            _d().logger.debug("Could not record workflow steering feedback", exc_info=True)

    # Resume must continue execution, not only update run state.
    action = (decision or {}).get("action")
    if action == "next_step":
        next_step_id = decision.get("step_id")
        wait_before = int(decision.get("wait_before_next") or 0)
        if next_step_id:
            try:
                from distr.core.workflow.run_briefing import maybe_pause_before_next_step

                with _d().get_session() as db:
                    run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
                    run_data = json.loads(run.run_data or "{}") if run and run.run_data else {}
                stored_result = str(run_data.get("waiting_result") or "")
                stored_passed = bool(run_data.get("waiting_passed", True))
                if maybe_pause_before_next_step(
                    run_id=run_id,
                    completed_step_id=step_id,
                    passed=stored_passed,
                    result_text=stored_result or optional_input,
                    next_step_id=int(next_step_id),
                ):
                    return {
                        "success": True,
                        "action": "waiting",
                        "waiting_kind": "step_review",
                    }
            except Exception:
                _d().logger.debug("step review checkpoint on resume failed", exc_info=True)
            try:
                if wait_before > 0:
                    import time
                    time.sleep(wait_before)
                os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(next_step_id)
                _d()._update_workflow_thread_step(next_step_id)
                dispatcher = _d().StepDispatcher()
                dispatch_result = dispatcher.run_in_workflow(int(next_step_id), int(run_id))
                return {
                    "success": True,
                    "action": "next_step",
                    "step_id": int(next_step_id),
                    "dispatch": dispatch_result,
                }
            except Exception as e:
                _d().logger.error("continue_waiting_step dispatch failed: %s", e, exc_info=True)
                try:
                    _d().complete_run(run_id, "failed")
                except Exception:
                    pass
                return {"error": f"Failed to dispatch next step: {e}", "status_code": 500}
    elif action == "end_run":
        status = decision.get("status", "completed")
        _d().complete_run(run_id, status)
        return {"success": True, "action": "end_run", "status": status}

    return decision


def _approved_workflow_matches(db, workflow_id, revision):
    from distr.core.workflow.draft_launch import workflow_definition_revision

    workflow = db.get(AutoWorkflow, workflow_id)
    return workflow is not None and workflow_definition_revision(db, workflow) == revision


def _stop_changed_approved_workflow(run_id):
    from distr.core.workflow.draft_launch import WORKFLOW_DEFINITION_CHANGED

    _d().complete_run(run_id, "failed", approval_definition_changed=True)
    return {"success": False, "status": "failed", "error": WORKFLOW_DEFINITION_CHANGED}


def _stop_approved_workflow_if_scope_changed(db, run, metadata):
    from distr.core.db.kanban import KanbanTicket, ProjectExecutionSession
    from distr.core.db.orchestrator import OrchestratorEvent
    from distr.core.workflow.draft_launch import (
        WORKFLOW_APPROVAL_FOLDER_CHANGED, WORKFLOW_APPROVAL_SCOPE_CHANGED,
        approved_draft_folder_matches, approved_draft_owns_scope,
    )

    event = db.query(OrchestratorEvent).filter_by(
        run_id=run.id, workflow_id=run.workflow_id, source="proactive_orchestrator",
        event_type="proactive_work_candidate", status="workflow_launched",
    ).first()
    owns_scope = approved_draft_owns_scope(db, run, event, metadata)
    if owns_scope and approved_draft_folder_matches(db, event, metadata):
        return None
    run_id = run.id
    reason = WORKFLOW_APPROVAL_FOLDER_CHANGED if owns_scope else WORKFLOW_APPROVAL_SCOPE_CHANGED
    warning = {"success": False, "status": "failed", "error": reason}
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    metadata.pop("waiting_kind", None)
    metadata.pop("waiting_prompt", None)
    metadata.pop("phase", None)
    metadata.update(approval_scope_changed=True, terminal_warning=reason)
    if owns_scope:
        metadata["approval_project_folder_changed"] = True
    if isinstance(metadata.get("result_packet"), dict):
        risk = metadata.get("risk_profile")
        packet = _d()._finalize_result_packet_for_terminal_run(
            metadata["result_packet"], run_id=run_id, status="failed", risk_profile=risk if isinstance(risk, dict) else {},
        )
        metadata["result_packet"] = {**packet, "summary": reason}
    stopped = db.query(AutoWorkflowRun).filter(
        AutoWorkflowRun.id == run_id, AutoWorkflowRun.status == run.status,
        AutoWorkflowRun.run_data == run.run_data, AutoWorkflowRun.current_step_id == run.current_step_id,
    ).update({
        AutoWorkflowRun.run_data: json.dumps(metadata),
        AutoWorkflowRun.status: "failed",
        AutoWorkflowRun.completed_at: _d().utc_now_naive(),
    }, synchronize_session=False)
    if not stopped:
        return {**warning, "status": "unconfirmed"}
    if owns_scope:
        # Re-read ticket ownership under the terminal write transaction.
        db.expire_all()
        if approved_draft_owns_scope(db, run, event, metadata):
            latest_run = db.query(AutoWorkflowRun.id).filter_by(ticket_id=run.ticket_id).order_by(AutoWorkflowRun.id.desc()).first()
            ticket = db.get(KanbanTicket, run.ticket_id)
            if latest_run and latest_run.id == run_id and ticket.workflow_status in {"running", "waiting"}:
                ticket.workflow_status = "failed"
    if event:
        event.status = "workflow_review_invalidated"
    active_routes = db.query(ProjectExecutionSession.project_id, ProjectExecutionSession.route_backend).filter(
        ProjectExecutionSession.run_id == run_id,
        ProjectExecutionSession.status.in_(("queued", "running", "waiting")),
    ).distinct().all()
    _d()._cancel_linked_execution_sessions(db, [run_id], reason=reason,
                                      event_type="approval_scope_changed")
    # A reassigned ticket belongs to its new scope. Keep its status and chat intact.
    board_id = run.board_id
    db.commit()
    if active_routes:
        from distr.core.project_cli_backends.registry import terminate_backend_process

        for project_id, backend in active_routes:
            try:
                terminate_backend_process(project_id, backend, board_id=board_id, execution_id=run_id,
                                          execution_kind="workflow")
            except Exception:
                _d().logger.debug("Could not stop the provider process for workflow run %d", run_id, exc_info=True)
    _d()._cleanup_run(run_id)
    _d().increment_workflow_updated()
    return warning


def workflow_accepts_worker_result(
    db, run, step_id: int, *, locked: bool = False, attempt_generation: int | None = None
) -> bool:
    if not _d().accepts_step_result(run, step_id):
        return False
    try:
        metadata = json.loads(run.run_data or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(metadata, dict):
        return False
    if attempt_generation is not None:
        current_gen = int(metadata.get("recovery_generation") or 0)
        if int(attempt_generation) != current_gen:
            return False
    if metadata.get("approved_workflow_revision") or metadata.get("source_type") == "proactive_workflow_draft":
        return _d()._stop_approved_workflow_if_scope_changed(db, run, metadata) is None
    if metadata.get("source_type") == "workflow_queue":
        if not locked and not _d()._queued_run_scope_error(db, run, metadata):
            return True
        if not locked:
            run = _d().lock_step_result_run(db, run.id)
            if not _d().accepts_step_result(run, step_id):
                return False
            try:
                metadata = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                metadata = None
        return _d()._stop_queued_run_if_scope_changed(
            db, run, metadata, claimed_step_id=step_id, accepting_result=True,
        ) is None
    return True


def _recheck_approved_step_dispatch(run_id: int, step_id: int, revision: str | None) -> dict | None:
    with _d().get_session() as db:
        run = db.get(AutoWorkflowRun, run_id)
        if not run or run.status not in {"running", "waiting"}:
            return {"success": False, "status": run.status if run else "missing"}
        try:
            scope = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            scope = None
        failure = _d()._stop_approved_workflow_if_scope_changed(db, run, scope)
        if failure:
            return failure
        if not _d().accepts_step_result(run, step_id):
            return {"success": False, "status": run.status, "ignored": True}
        if scope.get("approved_workflow_revision") == revision and _d()._approved_workflow_matches(db, run.workflow_id, revision):
            return None
    return _d()._stop_changed_approved_workflow(run_id)


def complete_run(run_id: int, status: str = "completed", *, approval_definition_changed: bool = False) -> bool:
    """Mark a run as terminal and clean up resources."""
    with _d().get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
        if not run:
            return False
        try:
            run_data = json.loads(run.run_data or "{}")
        except Exception:
            run_data = {}
        if any(run_data.get(flag) for flag in (
            "approval_definition_changed", "approval_scope_changed", "queue_scope_changed",
        )):
            return False
        if run_data.get("source_type") == "workflow_queue":
            run = _d().lock_step_result_run(db, run_id)
            if run is None:
                return False
            try:
                run_data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                run_data = None
            if (run.status not in ("running", "waiting")
                    and (not isinstance(run_data, dict) or run_data.get("queue_terminal_pending") != status
                         or run.status != status)):
                return False
            if _d()._stop_queued_run_if_scope_changed(db, run, run_data, accepting_result=True):
                return False
            run_data.pop("queue_terminal_pending", None)
        revision = run_data.get("approved_workflow_revision")
        if ((revision or run_data.get("source_type") == "proactive_workflow_draft")
                and run.status in {"running", "waiting"}):
            failure = _d()._stop_approved_workflow_if_scope_changed(db, run, run_data)
            if failure:
                return failure["status"] == "failed"
        if status == "completed" and revision and not _d()._approved_workflow_matches(db, run.workflow_id, revision):
            status = "failed"
            approval_definition_changed = True
        if approval_definition_changed:
            if run.status not in {"running", "waiting"}:
                return False
            from distr.core.db.orchestrator import OrchestratorEvent
            from distr.core.workflow.draft_launch import WORKFLOW_DEFINITION_CHANGED

            run_data["approval_definition_changed"] = True
            run_data["terminal_warning"] = WORKFLOW_DEFINITION_CHANGED
            run.run_data = json.dumps(run_data)
            event = db.query(OrchestratorEvent).filter_by(
                run_id=run.id, workflow_id=run.workflow_id, source="proactive_orchestrator",
                event_type="proactive_work_candidate", status="workflow_launched",
            ).first()
            if event:
                event.status = "workflow_review_invalidated"
        # A terminal run cannot still be waiting for a provider or approval.
        # Keep that history in events, but clear the actionable current-state
        # fields so Mission Control and Telegram do not show a stale question.
        for waiting_key in (
            "waiting_kind",
            "waiting_prompt",
            "waiting_result",
            "waiting_passed",
            "provider_preflight_pending",
            "provider_preflight_prompt",
            "pending_provider_selection",
            "pending_route_approval",
            "route_approval_pending",
            "route_approval_prompt",
        ):
            run_data.pop(waiting_key, None)
        packet = dict(run_data.get("result_packet") or {})
        risk_profile = dict(run_data.get("risk_profile") or {})
        workflow_id = run.workflow_id
        board_id = run.board_id
        raw_ticket_id = getattr(run, "ticket_id", None)
        # Persisted run rows contain an integer or NULL here. Keep terminal
        # finalization defensive at the boundary: proxy/mock/sentinel values
        # must never be interpreted as a real ticket and moved through lanes.
        ticket_id = (
            int(raw_ticket_id)
            if isinstance(raw_ticket_id, int) and not isinstance(raw_ticket_id, bool)
            else None
        )
        project_id = run_data.get("project_id")
        execution_session_id = run_data.get("execution_session_id")
        auto_retry: Dict[str, Any] | None = None
        forced_terminal_status = str(run_data.get("forced_terminal_status") or "").strip().lower()
        if forced_terminal_status and status == "completed":
            status = forced_terminal_status
        if status == "completed" and workflow_id:
            # Completion must reflect the gates: a run whose latest
            # review/ship-audit result failed cannot be "completed" just
            # because a later (report) step passed.
            from distr.core.workflow.router import failing_gate_steps

            failing_gates = failing_gate_steps(db, run_id=run_id, workflow_id=workflow_id)
            if failing_gates:
                status = "failed"
                gate_names = [g.name or f"Step {g.id}" for g in failing_gates]
                run_data["completion_blocked_by_gates"] = [int(g.id) for g in failing_gates]
                if not run_data.get("terminal_warning"):
                    run_data["terminal_warning"] = (
                        "Completion blocked: latest result failed for "
                        + ", ".join(repr(n) for n in gate_names)
                        + "; the run stopped without sign-off."
                    )
                run.run_data = json.dumps(run_data)
        if status == "completed":
            from distr.core.receipts import finalize_run_status

            step_contract = run_data.get("step_contract") if isinstance(run_data.get("step_contract"), dict) else {}
            worker_output = str(run_data.get("worker_output") or run_data.get("last_summary") or "")
            inline_receipts = run_data.get("receipts") if isinstance(run_data.get("receipts"), list) else None
            gate = finalize_run_status(
                status,
                receipts=inline_receipts,
                run_id=run_id,
                execution_session_id=int(execution_session_id) if str(execution_session_id or "").isdigit() else None,
                step_contract=step_contract,
                worker_output=worker_output,
                warning=run_data.get("terminal_warning"),
                db=db,
            )
            status = gate["status"]
            if gate.get("check") is not None:
                run_data["receipt_verification"] = gate["check"]
            if gate.get("warning"):
                run_data["terminal_warning"] = gate["warning"]
            run.run_data = json.dumps(run_data)
        if status == "completed":
            from distr.core.workflow.worktree_completion import completion_status_for_worktree

            status, run_data, merge_reason = completion_status_for_worktree(status, run_data)
            if merge_reason:
                run_data["terminal_warning"] = merge_reason
                run_data["needs_merge"] = True
            run.run_data = json.dumps(run_data)
            if str(run_data.get("worktree_status") or "").strip().lower() in {"applied", "applied_empty"}:
                # The merge already changed the project tree and removed the
                # worktree. Commit that fact before later evidence writes so a
                # rollback cannot leave the DB saying the worktree is still active.
                db.commit()
        if packet:
            packet = _d()._finalize_result_packet_for_terminal_run(
                packet,
                run_id=run_id,
                status=status,
                risk_profile=risk_profile,
            )
            requires_terminal_ui_quality = _d()._run_requires_terminal_ui_quality(run_data, packet)
            if requires_terminal_ui_quality:
                packet = _d()._record_packet_ui_quality_validation(
                    packet,
                    workflow_id=workflow_id,
                    run_id=run_id,
                    step_id=getattr(run, "current_step_id", None),
                    ticket_id=ticket_id,
                    board_id=board_id,
                    project_id=int(project_id) if str(project_id or "").isdigit() else None,
                    execution_session_id=int(execution_session_id) if str(execution_session_id or "").isdigit() else None,
                )
            e2e_smoke = _d()._is_e2e_smoke_workflow(workflow_id)
            if (
                status == "completed"
                and requires_terminal_ui_quality
                and _d()._packet_has_failed_ui_quality_validation(packet)
                and not e2e_smoke
            ):
                status = "failed"
                auto_retry = _d()._maybe_auto_dispatch_terminal_ui_correction(
                    db,
                    run=run,
                    packet=packet,
                    run_data=run_data,
                )
                if auto_retry:
                    status = "running"
            if e2e_smoke:
                enforced_status, updated_packet, missing_checks = status, packet, []
            else:
                enforced_status, updated_packet, missing_checks = _d().enforce_validation_requirements(
                    packet=packet,
                    run_status=status,
                    risk_profile=risk_profile,
                    requires_ui_quality=requires_terminal_ui_quality,
                )
            from distr.core.workflow.dogfood_gate import enforce_dogfood_exit_gate

            dogfood_status, updated_packet, dogfood_missing = enforce_dogfood_exit_gate(
                packet=updated_packet,
                run_status=enforced_status or status,
                workflow_id=workflow_id,
            )
            if dogfood_missing:
                missing_checks = list(missing_checks or []) + dogfood_missing
                _d().logger.info(
                    "complete_run: dogfood gate for run %s, missing=%s",
                    run_id,
                    ",".join(dogfood_missing),
                )
            status = dogfood_status or enforced_status or status
            # Validation gates may adjust terminal status after the first packet
            # finalization. Reconcile once more so the run, packet, chat, and TTS
            # all report the same terminal truth.
            updated_packet = _d()._finalize_result_packet_for_terminal_run(
                updated_packet,
                run_id=run_id,
                status=status,
                risk_profile=risk_profile,
            )
            status = updated_packet["status"]
            if run_data.get("terminal_warning"):
                updated_packet["summary"] = str(run_data["terminal_warning"])
            run_data["result_packet"] = updated_packet
            run.run_data = json.dumps(run_data)
        if status in ("completed", "failed", "cancelled", "blocked"):
            try:
                from distr.core.db.orchestrator import OrchestratorCorrectionAttempt
                _cancel_ts = _d().utc_now_naive()
                for _oca in db.query(OrchestratorCorrectionAttempt).filter(
                    OrchestratorCorrectionAttempt.run_id == int(run_id),
                    OrchestratorCorrectionAttempt.status == "queued",
                ).all():
                    _oca.status = "cancelled"
                    _oca.completed_at = _cancel_ts
            except Exception:
                pass
        # Publish terminal run state and its human-visible ticket lifecycle in
        # one transaction.  Previously the run became ``completed`` first and
        # the ticket moved to QA later in ``_finalize_terminal_run``. Pollers
        # could therefore observe an impossible transient state (completed run
        # + In Progress ticket) and persist a false qualification failure.
        if ticket_id:
            from distr.core.db.kanban import KanbanLane, KanbanTicket

            ticket = db.query(KanbanTicket).filter(
                KanbanTicket.id == int(ticket_id)
            ).first()
            if ticket:
                worktree_blocked = False
                if status == "completed":
                    from distr.core.kanban.canonical_launch import has_canonical_contract
                    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
                    from distr.core.kanban.validation import ValidationBlocked

                    from distr.core.workflow.worktree_completion import worktree_needs_merge

                    wt_path = str(run_data.get("worktree_path") or "").strip()
                    wt_status = str(run_data.get("worktree_status") or "").strip()
                    if worktree_needs_merge(run_data) or run_data.get("needs_merge"):
                        worktree_blocked = True
                        status = "blocked"
                        warning = str(
                            run_data.get("terminal_warning")
                            or "needs_merge: worktree changes were not merged to the project's main branch."
                        )
                        run_data["terminal_warning"] = warning
                        run_data["needs_merge"] = True
                        updated_packet = _d()._finalize_result_packet_for_terminal_run(
                            run_data.get("result_packet") or {},
                            run_id=run_id,
                            status=status,
                            risk_profile=risk_profile,
                        )
                        updated_packet["summary"] = warning
                        run_data["result_packet"] = updated_packet
                        run.run_data = json.dumps(run_data)
                        _d().append_ticket_audit_entry(
                            db,
                            ticket_id=int(ticket_id),
                            run_id=run_id,
                            step_id=None,
                            step_result_id=None,
                            execution_lane="workflow",
                            status="blocked",
                            final_verdict="fail",
                            summary="Blocked: worktree changes were not merged",
                            details=warning,
                        )
                    elif wt_path and wt_status in {"applied", "applied_empty"}:
                        _d().append_ticket_audit_entry(
                            db,
                            ticket_id=int(ticket_id),
                            run_id=run_id,
                            step_id=None,
                            step_result_id=None,
                            execution_lane="workflow",
                            status="completed",
                            final_verdict="pass",
                            summary=f"Applied worktree diff to main ({len(run_data.get('worktree_applied_files') or [])} file(s))",
                            details=(
                                f"Worktree: {wt_path} | Method: {run_data.get('worktree_apply_method') or 'none'} | "
                                f"Diff: {run_data.get('worktree_applied_summary') or 'No changes'}"
                            ),
                        )

                if status == "completed":
                    current_lane = db.query(KanbanLane).filter(
                        KanbanLane.id == int(ticket.lane_id)
                    ).first()
                    current_lane_name = str(
                        getattr(current_lane, "name", "") or ""
                    ).strip()
                    try:
                        if current_lane_name not in {"In Progress", "QA"}:
                            if has_canonical_contract(ticket):
                                raise ValidationBlocked("P0: The linked worker did not move the ticket to In Progress.")
                            move_ticket_to_delivery_lane(db, int(ticket_id), "In Progress")
                        if has_canonical_contract(ticket):
                            from distr.core.db.kanban import ProjectExecutionSession
                            from distr.core.kanban.canonical_packet import refresh_packet

                            latest_session = (
                                db.query(ProjectExecutionSession)
                                .filter(ProjectExecutionSession.run_id == int(run.id))
                                .order_by(ProjectExecutionSession.id.desc())
                                .first()
                            )
                            if latest_session is None:
                                from distr.core.kanban.run_evidence import ensure_canonical_evidence_packet

                                built = None
                                if not has_canonical_contract(ticket):
                                    built = ensure_canonical_evidence_packet(
                                        int(ticket_id),
                                        ticket=ticket,
                                        board_id=board_id,
                                        project_id=run_data.get("project_id"),
                                    )
                                if built is None:
                                    raise ValidationBlocked(
                                        "G1: Implementation close-out requires a canonical evidence packet."
                                    )
                            else:
                                try:
                                    refreshed = refresh_packet(db, latest_session, finished=True)
                                except ValidationBlocked:
                                    raise
                                except Exception as exc:
                                    raise ValidationBlocked(
                                        f"G1: Canonical evidence packet lookup failed ({type(exc).__name__})."
                                    ) from exc
                                if not refreshed:
                                    raise ValidationBlocked(
                                        "G1: Implementation close-out requires a canonical evidence packet."
                                    )
                        _record_workflow_qa_evidence_packet(
                            db,
                            ticket,
                            run,
                            run_data,
                            board_id=board_id,
                            project_id=run_data.get("project_id"),
                        )
                        move_ticket_to_delivery_lane(
                            db, int(ticket_id), "QA", raise_on_validation_failure=True,
                        )
                    except ValidationBlocked as exc:
                        from distr.core.incoming.telegram_updates import retain_qa_verification_failure

                        status = "failed"
                        warning = f"Independent verification stopped this run at {exc}"
                        if isinstance(ticket, KanbanTicket):
                            retain_qa_verification_failure(db, ticket, f"workflow-{run.id}", str(exc))
                        run_data["terminal_warning"] = warning
                        updated_packet = _d()._finalize_result_packet_for_terminal_run(
                            run_data.get("result_packet") or {},
                            run_id=run_id,
                            status=status,
                            risk_profile=risk_profile,
                        )
                        updated_packet["summary"] = warning
                        run_data["result_packet"] = updated_packet
                ticket.workflow_status = "blocked" if worktree_blocked else status
                if status == "completed":
                    from distr.core.workflow.reply_delivery import terminal_reply_scope

                    if isinstance(ticket, KanbanTicket):
                        run_data["terminal_reply_scope"] = terminal_reply_scope(db, ticket)
                    if (isinstance(ticket, KanbanTicket) and run.workflow is not None
                            and (_d()._workflow_run_settings(run.workflow)["execution_mode"] == "sequential"
                                 or bool(run_data.get("ticket_group_items")))
                            and run_data.get("skip_ticket_queue_advance") is not True):
                        scope = _d()._ticket_queue_handoff_scope(ticket)
                        if scope is not None and (board_id is None or board_id == scope["board_id"]):
                            run_data["queue_handoff_pending"] = scope
                            run.run_data = json.dumps(run_data)
        if status == "completed":
            other_active_run = (
                db.query(AutoWorkflowRun.id)
                .filter(
                    AutoWorkflowRun.workflow_id == run.workflow_id,
                    AutoWorkflowRun.id != run.id,
                    AutoWorkflowRun.status.in_(["running", "waiting"]),
                )
                .first()
            )
            if other_active_run is None:
                # A successful run may leave its conditional branches unused.
                db.query(AutoWorkflowStep).filter(
                    AutoWorkflowStep.workflow_id == run.workflow_id,
                    AutoWorkflowStep.status.in_(["pending", "queued"]),
                ).update(
                    {AutoWorkflowStep.status: "skipped"},
                    synchronize_session=False,
                )
        run.status = status
        run.completed_at = None if auto_retry else _d().utc_now_naive()
        if isinstance(run, AutoWorkflowRun) and status in {"completed", "failed", "cancelled", "blocked"}:
            from distr.core.incoming.telegram_updates import retain_ticket_workflow_report

            run_data["terminal_receipt_pending"] = status
            retain_ticket_workflow_report(run, run_data, (run_data.get("result_packet") or {}).get("summary"), db=db)
            run.run_data = json.dumps(run_data)
        elif run_data.get("source_type") == "workflow_queue":
            run.run_data = json.dumps(run_data)
        db.commit()
    _d().increment_workflow_updated()
    if auto_retry:
        try:
            os.environ["DECISIONS_WORKFLOW_STEP_ID"] = str(auto_retry["step_id"])
            _d()._update_workflow_thread_step(int(auto_retry["step_id"]))
            dispatcher = _d().StepDispatcher()
            dispatcher.run_in_workflow(int(auto_retry["step_id"]), int(run_id))
        except Exception:
            _d().logger.error("Auto-dispatched terminal correction failed for run %s", run_id, exc_info=True)
            try:
                _d().complete_run(run_id, "failed")
            except Exception:
                pass
        return True

    # Publish the committed outcome before optional artifact and audit work.
    summary = (run_data.get("result_packet") or {}).get("summary")
    summary = summary or (run_data.get("terminal_warning") if approval_definition_changed else None)
    summary = summary or f"Workflow run finished with status: {status}."
    _d().record_workflow_chat_event(run_id, "completed", status=status, summary=summary)

    try:
        if status == "completed" and workflow_id and isinstance(run_data, dict):
            from distr.core.workspace_memory.demo_artifact import write_demo_artifact
            from distr.core.workspace_memory.pickup_handoff import read_handoff_preview

            packet = run_data.get("result_packet") or {}
            ticket_title = ""
            if ticket_id:
                try:
                    from distr.core.db.kanban import KanbanTicket

                    with _d().get_session() as db:
                        t = db.query(KanbanTicket).filter(KanbanTicket.id == int(ticket_id)).first()
                        if t:
                            ticket_title = t.title or ""
                except Exception:
                    pass
            write_demo_artifact(
                workflow_id=int(workflow_id),
                run_id=run_id,
                ticket_title=ticket_title,
                handoff_summary=read_handoff_preview("runs", run_id),
                result_packet=packet if isinstance(packet, dict) else {},
            )
        if status == "failed" and workflow_id and isinstance(run_data, dict):
            packet = run_data.get("result_packet") or {}
            steps = packet.get("steps") or []
            last_fail = next(
                (s for s in reversed(steps) if str(s.get("status") or "").lower() == "failed"),
                None,
            )
            if last_fail and "playwright" in str(last_fail.get("step_name") or "").lower():
                from distr.core.workflow.dogfood_gate import create_playwright_failure_followup_ticket

                evidence = str(last_fail.get("result") or last_fail.get("step_result") or "")[:4000]
                create_playwright_failure_followup_ticket(
                    run_id=run_id,
                    workflow_id=workflow_id,
                    ticket_id=ticket_id,
                    board_id=board_id,
                    evidence=evidence,
                )
    except Exception:
        _d().logger.debug("demo artifact / playwright follow-up failed for run %s", run_id, exc_info=True)
    try:
        if workflow_id and isinstance(run_data, dict) and not approval_definition_changed:
            from distr.core.db.projects import Project
            from distr.core.db.workflow import AutoWorkflow
            from distr.core.workflow.skill_provision import provision_workflow_skills

            project_id = run_data.get("project_id")
            route = run_data.get("execution_route") or {}
            backend_id = route.get("backend") or route.get("backend_id") or "pi"
            with _d().get_session() as db:
                wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
                project = None
                if project_id:
                    project = db.query(Project).filter(Project.id == int(project_id)).first()
                if wf and project and getattr(project, "folder_location", None):
                    provision_workflow_skills(
                        workflow=wf,
                        project_folder=project.folder_location,
                        backend_id=str(backend_id),
                        chain_type="post_chain",
                        run_id=run_id,
                        workflow_id=workflow_id,
                        ticket_id=ticket_id,
                        board_id=board_id,
                        project_id=getattr(project, "id", None),
                    )
    except Exception:
        _d().logger.debug("Could not provision post_chain skills for run %s", run_id, exc_info=True)
    try:
        from distr.core.qualification import record_workflow_qualification

        record_workflow_qualification(
            run_data=run_data if isinstance(run_data, dict) else {},
            status=status,
            packet=(run_data.get("result_packet") or {}) if isinstance(run_data, dict) else {},
        )
    except Exception:
        # Qualification evidence must never interfere with customer workflow
        # finalization. The release report will show the missing run instead.
        _d().logger.debug("Could not record qualification evidence for run %s", run_id, exc_info=True)
    try:
        from distr.core.orchestration_events import emit_orchestration_event

        emit_orchestration_event(
            source="workflow",
            event_type="workflow_run_completed",
            status=status,
            workflow_id=workflow_id,
            run_id=run_id,
            ticket_id=ticket_id,
            board_id=board_id,
            summary=summary,
        )
        _d().increment_workflow_updated()
    except Exception:
        _d().logger.debug("Could not emit orchestrator workflow_run_completed event", exc_info=True)
    try:
        if board_id is not None:
            from distr.gui.web.kanban_events import increment_kanban_updated
            _d().increment_kanban_updated(board_id=board_id, event_type="run_completed", payload={
                "run_id": run_id,
                "ticket_id": ticket_id,
                "status": status,
            })
    except Exception:
        _d().logger.debug("Could not emit run_completed kanban event", exc_info=True)
    _d()._finalize_terminal_run(run_id, workflow_id, status)
    _d()._clear_workflow_env()
    return True


def _verify_independent_qa_evidence(db, run, run_data: dict[str, Any]) -> dict[str, Any] | None:
    """Independently verify that the run's review cleared and tests passed.

    Returns a structured evidence dict to attach to ``workflow_qa_evidence``
    only when durable DB records prove BOTH:
      1. The latest independent review step result passed with no hold findings
         and no failing orchestrator validation verdict.
      2. Concrete passing test/check evidence was recorded and no subsequent
         execution session failed.
    Returns ``None`` (fail-closed) otherwise so no QA receipt is written and
    G1 holds.
    """
    import re
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflowStep, AutoWorkflowStepResult
    from distr.core.workflow.router import _release_hold_findings

    steps = (
        db.query(AutoWorkflowStep)
        .filter(AutoWorkflowStep.workflow_id == int(run.workflow_id))
        .all()
        if run.workflow_id
        else []
    )
    review_step_ids: set[int] = set()
    for s in steps:
        cfg = {}
        try:
            cfg = json.loads(s.config or "{}") if isinstance(s.config, str) else (s.config or {})
        except Exception:
            cfg = {}
        role = str((cfg if isinstance(cfg, dict) else {}).get("step_role") or "").strip().lower()
        name_low = str(s.name or "").strip().lower()
        if role in {"review", "validation"} or "independently review" in name_low or "review and validate" in name_low:
            review_step_ids.add(int(s.id))
    if not review_step_ids:
        return None

    latest_review = (
        db.query(AutoWorkflowStepResult)
        .filter(
            AutoWorkflowStepResult.run_id == int(run.id),
            AutoWorkflowStepResult.step_id.in_(review_step_ids),
        )
        .order_by(AutoWorkflowStepResult.id.desc())
        .first()
    )
    if latest_review is None or str(latest_review.status or "").strip().lower() != "passed":
        return None

    review_text = str(latest_review.agent_response or "").strip()
    if not review_text:
        return None
    if _release_hold_findings(review_text, {"step_role": "review"}):
        return None

    # If an orchestrator validation record exists for this review step, it must pass.
    try:
        from distr.core.db.orchestrator import OrchestratorValidationRecord

        val_rec = (
            db.query(OrchestratorValidationRecord)
            .filter(
                OrchestratorValidationRecord.run_id == int(run.id),
                OrchestratorValidationRecord.step_id == int(latest_review.step_id),
            )
            .order_by(OrchestratorValidationRecord.id.desc())
            .first()
        )
        if val_rec is not None and str(val_rec.verdict or "").strip().lower() != "pass":
            return None
    except Exception:
        # Fail closed: a lookup error is not evidence that validation passed.
        return None

    # Check latest execution session for the review step and overall run tail.
    review_session = (
        db.query(ProjectExecutionSession)
        .filter(
            ProjectExecutionSession.run_id == int(run.id),
            ProjectExecutionSession.step_id == int(latest_review.step_id),
        )
        .order_by(ProjectExecutionSession.id.desc())
        .first()
    )
    if review_session is not None and (
        str(review_session.status or "").strip().lower() != "completed" or bool(str(review_session.error or "").strip())
    ):
        return None

    latest_session = (
        db.query(ProjectExecutionSession)
        .filter(ProjectExecutionSession.run_id == int(run.id))
        .order_by(ProjectExecutionSession.id.desc())
        .first()
    )
    if latest_session is not None and str(latest_session.status or "").strip().lower() in {
        "failed", "blocked", "error", "timed_out",
    }:
        return None

    # Require concrete passing test/check evidence in the passed review (or polish) output
    # and reject explicit failing test results in ticket scope.
    evidence_texts = [review_text]
    if review_session is not None and review_session.output_packet:
        evidence_texts.append(str(review_session.output_packet))
    combined = "\n".join(evidence_texts)

    # Reject if tests explicitly failed without being marked pre-existing/out-of-scope.
    for line in review_text.splitlines():
        low = line.lower()
        if re.search(r"\b[1-9]\d*\s+failed\b|\btests?\s+failed\b|\bpytest\s+failed\b", low):
            if not any(tok in low for tok in ("pre-existing", "preexisting", "out-of-scope", "out of scope", "unrelated")):
                return None

    passed_matches = [
        line.strip()[:220]
        for line in review_text.splitlines()
        if re.search(r"(?i)\b(?:[1-9]\d*\s+passed|tests?\s+passed|all\s+\d+\s+.*passed|checks?\s+passed)\b", line)
    ]
    if not passed_matches:
        return None

    return {
        "review_step_id": int(latest_review.step_id),
        "review_step_result_id": int(latest_review.id),
        "review_session_id": int(review_session.id) if review_session is not None else None,
        "review_status": "passed",
        "test_evidence": passed_matches[:5],
    }


QA_RECEIPT_GATE_VERSION = "2027-01-01.h7.v2"


def _record_workflow_qa_evidence_packet(
    db,
    ticket,
    run,
    run_data: dict[str, Any],
    *,
    board_id: int | None,
    project_id: int | None,
) -> dict[str, Any] | None:
    """Write a signed QA evidence receipt ONLY after independent review + test checks pass.

    Fail-closed: if the run has no passed independent review, has open blockers,
    or lacks passing test evidence (or has failed ticket tests), no receipt is
    written and G1 holds.
    """
    import subprocess
    from distr.core.db.kanban import KanbanBoard, KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.kanban.canonical_launch import has_canonical_contract
    from distr.core.kanban.released_evidence import record_verified_release
    from distr.core.kanban.validation import inspect_ticket_validation

    if not isinstance(ticket, KanbanTicket) or has_canonical_contract(ticket):
        return None
    resolved_board_id = board_id or (ticket.lane.board_id if ticket.lane else None)
    board = db.get(KanbanBoard, int(resolved_board_id)) if resolved_board_id else None
    resolved_project_id = (
        project_id
        or ticket.linked_project_id
        or (board.default_project_id if board else None)
        or run_data.get("project_id")
    )
    if not resolved_board_id or not resolved_project_id:
        return None
    if inspect_ticket_validation(ticket.id, board_id=int(resolved_board_id), project_id=int(resolved_project_id)) is not None:
        return None

    verified = _verify_independent_qa_evidence(db, run, run_data)
    if verified is None:
        return None

    project = db.get(Project, int(resolved_project_id))
    if project is None or not project.folder_location:
        return None
    rev_proc = subprocess.run(
        ["git", "-C", str(project.folder_location), "rev-parse", "HEAD"],
        capture_output=True, text=True, timeout=8, check=False,
    )
    revision = (rev_proc.stdout or "").strip()
    if rev_proc.returncode != 0 or len(revision) != 40:
        return None
    try:
        notes = json.loads(ticket.context_notes or "{}")
    except (TypeError, ValueError):
        notes = {}
    if not isinstance(notes, dict):
        notes = {}
    summary = str(
        (run_data.get("result_packet") or {}).get("summary")
        or run_data.get("step_review_result")
        or f"Workflow run {run.id} passed independent review and tests."
    ).strip()[:1200]
    notes["workflow_qa_evidence"] = {
        "gate_version": QA_RECEIPT_GATE_VERSION,
        "checked_commit": revision,
        "run_id": int(run.id),
        "workflow_id": int(run.workflow_id) if run.workflow_id else None,
        "revision": revision,
        "worktree_status": str(run_data.get("worktree_status") or ""),
        "summary": summary,
        **verified,
    }
    ticket.context_notes = json.dumps(notes)
    db.flush()
    return record_verified_release(
        ticket,
        project,
        board_id=int(resolved_board_id),
        revision=revision,
        target="qa",
        note_keys=["workflow_qa_evidence"],
        review=summary or f"Workflow run {run.id} cleared independent review and tests.",
        owner_request=f"Ticket #{ticket.id}: {ticket.title or 'Workflow execution'}",
    )


def audit_ticket_qa_receipts(
    db,
    ticket_ids: list[int],
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Dry-run-by-default audit of ticket QA receipts against `_verify_independent_qa_evidence`.

    - Stamps are checked against `QA_RECEIPT_GATE_VERSION`; unstamped or older receipts are rechecked.
    - Unreadable/corrupt `context_notes` or `run_data` are reported separately and never mutated.
    - Only confirmed failures are marked `stale_failed` / `needs_rerun=True`.
    """
    from distr.core.db.kanban import KanbanTicket

    rows: list[dict[str, Any]] = []
    counts = {"passed": 0, "stale_failed": 0, "unreadable": 0, "missing": 0}

    for raw_id in ticket_ids or []:
        tid = int(raw_id)
        ticket = db.get(KanbanTicket, tid)
        if ticket is None:
            counts["missing"] += 1
            rows.append({
                "ticket_id": tid,
                "status": "missing",
                "unstamped": True,
                "rechecked": False,
                "needs_rerun": False,
                "reason": "Ticket not found",
            })
            continue

        raw_notes = ticket.context_notes
        if raw_notes:
            try:
                notes = json.loads(raw_notes)
                if not isinstance(notes, dict):
                    raise ValueError("context_notes is not a JSON object")
            except (TypeError, ValueError) as exc:
                counts["unreadable"] += 1
                rows.append({
                    "ticket_id": tid,
                    "title": ticket.title,
                    "status": "unreadable",
                    "unstamped": True,
                    "rechecked": False,
                    "needs_rerun": False,
                    "reason": f"Unreadable context_notes JSON: {exc}",
                })
                continue
        else:
            notes = {}

        qa_ev = notes.get("workflow_qa_evidence")
        if qa_ev is not None and not isinstance(qa_ev, dict):
            counts["unreadable"] += 1
            rows.append({
                "ticket_id": tid,
                "title": ticket.title,
                "status": "unreadable",
                "unstamped": True,
                "rechecked": False,
                "needs_rerun": False,
                "reason": "workflow_qa_evidence is not a JSON object",
            })
            continue

        gate_ver = str((qa_ev or {}).get("gate_version") or "").strip()
        unstamped = gate_ver != QA_RECEIPT_GATE_VERSION
        run_id = (qa_ev or {}).get("run_id")
        run = db.get(AutoWorkflowRun, int(run_id)) if run_id else None
        if run is None:
            run = (
                db.query(AutoWorkflowRun)
                .filter(AutoWorkflowRun.ticket_id == tid)
                .order_by(AutoWorkflowRun.id.desc())
                .first()
            )
        if run is None:
            counts["missing"] += 1
            rows.append({
                "ticket_id": tid,
                "title": ticket.title,
                "status": "missing",
                "gate_version": gate_ver or None,
                "unstamped": unstamped,
                "rechecked": False,
                "needs_rerun": True,
                "reason": "No workflow run found to verify QA receipt",
            })
            continue

        try:
            run_data = json.loads(run.run_data or "{}")
            if not isinstance(run_data, dict):
                raise ValueError("run_data is not a JSON object")
        except (TypeError, ValueError) as exc:
            counts["unreadable"] += 1
            rows.append({
                "ticket_id": tid,
                "title": ticket.title,
                "run_id": int(run.id),
                "status": "unreadable",
                "gate_version": gate_ver or None,
                "unstamped": unstamped,
                "rechecked": False,
                "needs_rerun": False,
                "reason": f"Unreadable run_data JSON on run #{run.id}: {exc}",
            })
            continue

        verified = _verify_independent_qa_evidence(db, run, run_data)
        if verified is not None:
            counts["passed"] += 1
            rows.append({
                "ticket_id": tid,
                "title": ticket.title,
                "run_id": int(run.id),
                "status": "passed",
                "gate_version": gate_ver or None,
                "checked_commit": (qa_ev or {}).get("checked_commit") or (qa_ev or {}).get("revision"),
                "unstamped": unstamped,
                "rechecked": True,
                "needs_rerun": False,
                "reason": "Verified against _verify_independent_qa_evidence",
                "test_evidence_count": len(verified.get("test_evidence") or []),
            })
        else:
            counts["stale_failed"] += 1
            rows.append({
                "ticket_id": tid,
                "title": ticket.title,
                "run_id": int(run.id),
                "status": "stale_failed",
                "gate_version": gate_ver or None,
                "checked_commit": (qa_ev or {}).get("checked_commit") or (qa_ev or {}).get("revision"),
                "unstamped": unstamped,
                "rechecked": True,
                "needs_rerun": True,
                "reason": "Failed tightened _verify_independent_qa_evidence gate; needs rerun or re-review",
            })

    return {
        "dry_run": bool(dry_run),
        "gate_version": QA_RECEIPT_GATE_VERSION,
        "tickets": rows,
        "summary": counts,
    }

"""Ticket CLI dispatch: memory enrichment and workflow run wiring for IDE bridge callbacks."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session


def enrich_kanban_ticket_cli_instruction(
    session: Session,
    *,
    ticket_id: int,
    project_id: int,
    board_id: int | None,
    base_instruction: str,
    run_id: int | None = None,
    linked_workflow_id: int | None = None,
) -> str:
    """Prepend workspace pickup brief and quality standards to a ticket CLI instruction."""
    instruction = (base_instruction or "").strip()
    parts: list[str] = []

    try:
        from distr.core.workspace_memory.lifecycle import hook_ensure_workspace
        from distr.core.workspace_memory.pickup_handoff import build_pickup_brief, load_decisions_json

        hook_ensure_workspace("tickets", ticket_id, reason="send_to_cli")
        hook_ensure_workspace("projects", project_id, reason="send_to_cli")
        if linked_workflow_id:
            hook_ensure_workspace("workflows", int(linked_workflow_id), reason="send_to_cli")

        brief = build_pickup_brief(
            entity_type="tickets",
            entity_id=ticket_id,
            decisions=load_decisions_json("tickets", ticket_id),
        )
        if brief.strip():
            parts.append(brief.strip())
    except Exception:
        pass

    try:
        from distr.core.workflow.standards_memory import build_standards_context

        standards = build_standards_context(board_id=board_id)
        if standards.strip():
            parts.append(standards.strip())
    except Exception:
        pass

    if run_id:
        try:
            from distr.core.workflow.steering_memory import build_steering_context_for_run_id

            steering = build_steering_context_for_run_id(run_id)
            if steering.strip():
                parts.append(steering.strip())
        except Exception:
            pass

    if not parts:
        return instruction
    prefix = "\n\n---\n\n".join(parts)
    if not instruction:
        return prefix
    return f"{prefix}\n\n---\n\n{instruction}"


def create_ticket_cli_dispatch_run(
    session: Session,
    *,
    audit_workflow_id: int,
    step_id: int,
    ticket_id: int,
    project_id: int,
    board_id: int | None,
    ide_mode: bool,
    backend_id: str,
    board_user_request: bool = False,
) -> int:
    """Create a workflow run so IDE plugin bridge URLs resolve for kanban ticket pushes."""
    from distr.core.db.workflow import AutoWorkflowRun

    run_data: dict[str, Any] = {
        "project_id": project_id,
        "ticket_dispatch": True,
        "dispatch_backend": backend_id,
    }
    if board_user_request:
        run_data["board_user_request"] = True
    if ide_mode:
        run_data["waiting_kind"] = "ide_handoff"
        run_data["ide_handoff_pending"] = True

    run = AutoWorkflowRun(
        workflow_id=int(audit_workflow_id),
        status="waiting" if ide_mode else "running",
        current_step_id=int(step_id),
        ticket_id=int(ticket_id),
        board_id=int(board_id) if board_id else None,
        run_data=json.dumps(run_data),
    )
    session.add(run)
    session.flush()
    return int(run.id)


def close_unstarted_ticket_cli_dispatch(
    session: Session, run_id: int, *, status: str, reason: str,
) -> bool:
    """Close a provisional run that never acquired an execution session."""
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import AutoWorkflowStep
    from distr.core.workflow.runtime_contract import lock_step_result_run

    run = lock_step_result_run(session, run_id)
    if run is None or run.completed_at is not None or run.status not in {"running", "waiting"}:
        return False
    data = json.loads(run.run_data or "{}")
    if not data.get("ticket_dispatch") or session.query(ProjectExecutionSession.id).filter_by(run_id=run.id).first():
        return False

    data["terminal_warning"] = reason
    data.pop("waiting_kind", None)
    data.pop("ide_handoff_pending", None)
    run.run_data = json.dumps(data)
    run.status = status
    run.completed_at = utc_now_naive()
    step = session.get(AutoWorkflowStep, run.current_step_id) if run.current_step_id else None
    if step and step.workflow_id == run.workflow_id and step.status in {"running", "waiting"}:
        step.status = status
    return True


def close_finished_ticket_cli_dispatch(session: Session, execution) -> None:
    """Settle the synthetic dispatch run alongside its final direct CLI session."""
    if execution.origin != "kanban_ticket" or execution.route_type != "project_cli" or not execution.run_id:
        return

    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflowStep
    from distr.core.workflow.runtime_contract import lock_step_result_run

    run = lock_step_result_run(session, execution.run_id)
    if (
        run is None or run.completed_at is not None or run.status not in {"running", "waiting"}
        or (run.ticket_id, run.workflow_id, run.current_step_id)
        != (execution.ticket_id, execution.workflow_id, execution.step_id)
    ):
        return
    try:
        data = json.loads(run.run_data or "{}")
    except ValueError:
        return
    if not isinstance(data, dict) or data.get("ticket_dispatch") is not True or data.get("project_id") != execution.project_id:
        return
    sibling = session.query(ProjectExecutionSession.id).filter(
        ProjectExecutionSession.run_id == run.id,
        ProjectExecutionSession.id != execution.id,
        ProjectExecutionSession.completed_at.is_(None),
        ProjectExecutionSession.status.in_(("queued", "initializing", "running", "waiting", "paused", "needs_input")),
    ).first()
    if sibling:
        return

    data["execution_session_id"] = execution.id
    data["worker_status"] = execution.status
    if execution.error:
        data["terminal_warning"] = execution.error
    run.run_data = json.dumps(data)
    run.status = "failed" if execution.status == "blocked" else execution.status
    run.completed_at = execution.completed_at
    step = session.get(AutoWorkflowStep, execution.step_id) if execution.step_id else None
    if step and step.workflow_id == run.workflow_id and step.status in {"running", "waiting"}:
        step.status = run.status

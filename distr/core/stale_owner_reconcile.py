"""Finalize stuck running/busy owners without resuming or dispatching work.

A thread, turn, workflow, run, session, or automation-run marked running is
left alone only when this process can prove a live owner: a live pid or
process, an in-memory active turn, or recent activity inside the live window.
Everything else is marked interrupted or cancelled with a reason and timestamp.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from distr.core.work_status_reconcile import (
    format_age,
    latest_activity_epoch,
    owner_is_live,
    present_thread_execution,
)

logger = logging.getLogger(__name__)

_OPEN = frozenset({"running", "in_progress", "executing", "initializing", "queued", "busy", "starting"})
DEFAULT_RECONCILE_SECONDS = 10 * 60


def reconcile_interval_seconds() -> int:
    raw = os.environ.get("DECISIONS_STALE_OWNER_RECONCILE_SECONDS", "").strip()
    try:
        return max(60, int(raw)) if raw else DEFAULT_RECONCILE_SECONDS
    except ValueError:
        return DEFAULT_RECONCILE_SECONDS


def _now() -> datetime:
    from distr.core.db.time import utc_now_naive

    return utc_now_naive()


def _params(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _active_turn(chat_id: int) -> bool:
    try:
        from distr.core.turn_runtime import active_turn_registered

        return bool(active_turn_registered(int(chat_id)))
    except Exception:
        return False


def _process_live(chat_id: int, execution: dict[str, Any]) -> bool:
    session_id = execution.get("execution_session_id")
    project_id = execution.get("project_id")
    backend = execution.get("backend_id") or execution.get("backend")
    if session_id is None or project_id is None or not backend:
        return False
    try:
        from distr.core.project_cli_backends.registry import backend_process_registered

        return bool(
            backend_process_registered(
                int(project_id),
                str(backend),
                board_id=execution.get("board_id"),
                execution_id=int(session_id),
                execution_kind="development_session",
            )
        )
    except Exception:
        return False


def thread_owner_proof(chat_id: int, execution: dict[str, Any] | None, *, modified_date: Any = None) -> dict[str, Any]:
    """Build the liveness proof the Development view and reconciler share.

    Chat ``modified_date`` is not proof: opening or renaming a thread must not
    keep a dead ``development.execution.status`` looking live.
    """
    row = dict(execution or {})
    return {
        "pid": row.get("pid"),
        "active_turn": _active_turn(chat_id),
        "process_live": _process_live(chat_id, row),
        "job_queue_live": False,
        "heartbeat_at": row.get("heartbeat_at"),
        "last_activity_at": row.get("last_activity_at") or row.get("activity_at"),
        "updated_at": row.get("updated_at"),
        "started_at": row.get("started_at"),
    }


def view_thread_execution(
    chat_id: int,
    execution: dict[str, Any] | None,
    *,
    modified_date: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Development list/badge status. Running requires a live owner."""
    proof = thread_owner_proof(chat_id, execution)
    return present_thread_execution(execution, proof, now=now)


def _stamp_reason(data: dict[str, Any], reason: str, when: datetime) -> dict[str, Any]:
    data = dict(data)
    data["interrupted"] = True
    data["interrupt_reason"] = reason
    data["interrupted_at"] = when.replace(tzinfo=timezone.utc).isoformat()
    return data


def finalize_development_execution(chat_id: int, *, reason: str, status: str = "interrupted") -> bool:
    """If development.execution is still open, write a terminal status. Never dispatches."""
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        if chat is None or chat.parent_id is not None:
            return False
        params = _params(chat.params)
        development = params.get("development") if isinstance(params.get("development"), dict) else {}
        execution = development.get("execution") if isinstance(development.get("execution"), dict) else {}
        current = str(execution.get("status") or "").strip().lower()
        if current not in _OPEN and params.get("active_turn_chat_row_id") is None:
            return False
        when = _now()
        execution = dict(execution)
        execution.update({
            "status": status,
            "interrupted": status == "interrupted",
            "activity_status": status,
            "completed_at": when.isoformat(),
            "interrupt_reason": reason,
        })
        development["execution"] = execution
        params["development"] = development
        params.pop("active_turn_chat_row_id", None)
        chat.params = json.dumps(params, ensure_ascii=False)
        db.commit()
    return True


def reconcile_stale_owners(*, reason: str = "periodic", now: datetime | None = None, force: bool = False) -> dict[str, Any]:
    """Mark orphan running owners interrupted/cancelled. Never starts work."""
    from distr.core.db import Chat, ChatTurnEvent, get_session
    from distr.core.db.automation import AutomationRun
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun

    when = now or _now()
    epoch = when.replace(tzinfo=timezone.utc).timestamp() if when.tzinfo is None else when.timestamp()
    changed = {
        "threads": 0,
        "turns": 0,
        "workflows": 0,
        "runs": 0,
        "sessions": 0,
        "automation_runs": 0,
        "tickets": 0,
        "unmerged_runs": 0,
    }
    with get_session() as db:
        chats = db.query(Chat).filter(Chat.parent_id.is_(None)).all()
        for chat in chats:
            params = _params(chat.params)
            development = params.get("development") if isinstance(params.get("development"), dict) else {}
            execution = development.get("execution") if isinstance(development.get("execution"), dict) else {}
            status = str(execution.get("status") or "").strip().lower()
            pointer = params.get("active_turn_chat_row_id")
            busy = status in _OPEN or pointer is not None or str(
                (development.get("operator_lifecycle") or {}).get("state") or ""
            ).lower() == "active"
            if not busy:
                continue
            proof = thread_owner_proof(int(chat.id), execution)
            if not force and owner_is_live(proof, now=epoch):
                continue
            age = format_age(latest_activity_epoch(proof) or chat.modified_date, now=epoch)
            execution = dict(execution)
            execution.update({
                "status": "interrupted",
                "interrupted": True,
                "activity_status": "interrupted",
                "completed_at": when.isoformat(),
                "interrupt_reason": reason,
                "age": age,
                "summary": execution.get("summary") or f"interrupted ({age})",
            })
            development["execution"] = execution
            lifecycle = development.setdefault("operator_lifecycle", {})
            lifecycle["state"] = "idle"
            lifecycle["updated_at"] = when.isoformat()
            params["development"] = development
            params.pop("active_turn_chat_row_id", None)
            chat.params = json.dumps(params, ensure_ascii=False)
            changed["threads"] += 1

        open_turns = (
            db.query(ChatTurnEvent)
            .filter(ChatTurnEvent.status.in_(tuple(_OPEN)))
            .all()
        )
        terminal_turns = {
            (int(row.chat_id), int(row.turn_id))
            for row in db.query(ChatTurnEvent.chat_id, ChatTurnEvent.turn_id)
            .filter(ChatTurnEvent.event_type.in_(("turn_completed", "turn_failed", "turn_cancelled")))
            .all()
        }
        for event in open_turns:
            key = (int(event.chat_id), int(event.turn_id))
            if key in terminal_turns:
                continue
            proof = {
                "active_turn": _active_turn(int(event.chat_id)),
                "modified_date": event.modified_date,
                "started_at": event.created_date,
                "updated_at": event.modified_date,
            }
            if not force and owner_is_live(proof, now=epoch):
                continue
            event.status = "interrupted"
            event.completed_date = when
            changed["turns"] += 1

        for workflow in db.query(AutoWorkflow).filter(AutoWorkflow.status.in_(("in_progress", "running", "busy"))).all():
            proof = {"modified_date": workflow.modified_date, "updated_at": workflow.modified_date}
            if not force and workflow.chat_id and _active_turn(int(workflow.chat_id)):
                continue
            if not force and owner_is_live(proof, now=epoch):
                continue
            workflow.status = "interrupted"
            changed["workflows"] += 1

        for run in db.query(AutoWorkflowRun).filter(
            AutoWorkflowRun.status.in_(("running", "in_progress", "queued", "initializing")),
            AutoWorkflowRun.completed_at.is_(None),
        ).all():
            session = (
                db.query(ProjectExecutionSession)
                .filter(ProjectExecutionSession.run_id == run.id)
                .order_by(ProjectExecutionSession.id.desc())
                .first()
            )
            proof = {
                "active_turn": bool(run.chat_id and _active_turn(int(run.chat_id))),
                "started_at": run.started_at,
                "updated_at": getattr(session, "updated_at", None),
                "session_updated_at": getattr(session, "updated_at", None),
            }
            if not force and owner_is_live(proof, now=epoch):
                continue
            try:
                run_data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                run_data = {}
            if isinstance(run_data, dict) and run_data.get("resume_pending") and reason in {"quit", "startup"}:
                # Dispatcher recovery owns this run. Do not cancel it.
                continue
            if reason == "quit":
                # Quit checkpoints workflow runs for resume. Never cancel them here.
                continue
            run.status = "interrupted"
            run.completed_at = when
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            stamped = _stamp_reason(data, reason, when)
            stamped["interrupt_reason"] = reason
            run.run_data = json.dumps(stamped)
            changed["runs"] += 1

        for session in db.query(ProjectExecutionSession).filter(
            ProjectExecutionSession.status.in_(("running", "queued", "initializing", "in_progress")),
            ProjectExecutionSession.completed_at.is_(None),
        ).all():
            proof = {
                "started_at": session.started_at,
                "updated_at": session.updated_at,
                "session_updated_at": session.updated_at,
            }
            if not force and owner_is_live(proof, now=epoch):
                continue
            if reason == "quit" and session.run_id:
                linked = db.get(AutoWorkflowRun, int(session.run_id))
                if linked is not None and linked.completed_at is None and linked.status in {
                    "running", "queued", "initializing", "in_progress", "waiting",
                }:
                    continue
            session.status = "interrupted"
            session.completed_at = when
            session.error = session.error or f"interrupted: {reason}"
            changed["sessions"] += 1

        for run in db.query(AutomationRun).filter(
            AutomationRun.status.in_(("running", "in_progress", "queued")),
            AutomationRun.completed_at.is_(None),
        ).all():
            proof = {"started_at": run.started_at}
            if not force and owner_is_live(proof, now=epoch):
                continue
            if reason == "quit":
                continue
            run.status = "interrupted"
            run.completed_at = when
            try:
                data = json.loads(run.run_data or "{}")
            except (TypeError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            run.run_data = json.dumps(_stamp_reason(data, reason, when))
            changed["automation_runs"] += 1

        from distr.core.db.kanban import KanbanTicket

        changed["tickets"] = 0
        for ticket in db.query(KanbanTicket).filter(
            KanbanTicket.workflow_status.in_(("running", "waiting", "in_progress", "starting")),
        ).all():
            latest_run = (
                db.query(AutoWorkflowRun)
                .filter(AutoWorkflowRun.ticket_id == ticket.id)
                .order_by(AutoWorkflowRun.id.desc())
                .first()
            )
            proof = {
                "active_turn": bool(latest_run and latest_run.chat_id and _active_turn(int(latest_run.chat_id))),
                "started_at": getattr(latest_run, "started_at", None),
                "updated_at": ticket.modified_date,
                "modified_date": ticket.modified_date,
            }
            if not force and owner_is_live(proof, now=epoch):
                continue
            if reason == "quit" and latest_run is not None and latest_run.completed_at is None and latest_run.status in {
                "running", "queued", "initializing", "in_progress", "waiting",
            }:
                continue
            ticket.workflow_status = "interrupted"
            changed["tickets"] += 1

        db.commit()

    try:
        from distr.core.workflow.worktree_completion import reconcile_unmerged_completed_runs

        merge_report = reconcile_unmerged_completed_runs()
        changed["unmerged_runs"] = int(merge_report.get("demoted") or 0)
    except Exception:
        logger.warning("Unmerged worktree reconcile failed", exc_info=True)
        changed["unmerged_runs"] = 0

    total = sum(changed.values())
    logger.info(
        "Stale owner reconcile (%s): finalized %d item(s) threads=%d turns=%d workflows=%d runs=%d sessions=%d automation_runs=%d tickets=%d unmerged_runs=%d",
        reason,
        total,
        changed["threads"],
        changed["turns"],
        changed["workflows"],
        changed["runs"],
        changed["sessions"],
        changed["automation_runs"],
        changed["tickets"],
        changed.get("unmerged_runs", 0),
    )
    return {"reason": reason, "finalized": total, **changed, "executed": False}


def finalize_open_executions_on_exit() -> dict[str, Any]:
    """Quit path: checkpoint resumable work. Do not cancel workflow runs."""
    from distr.core.resume_recovery import checkpoint_open_work_for_quit

    checkpoint = checkpoint_open_work_for_quit()
    # Threads and turns that are not resume candidates still need a terminal
    # status if they have no checkpoint. Workflow runs stay running for recovery.
    result = reconcile_stale_owners(reason="quit", force=True)
    result["checkpoint"] = checkpoint
    result["cancelled_runs"] = 0
    return result


def finalize_thread_if_unowned(chat_id: int, *, reason: str) -> bool:
    """Finally-path helper: if this thread still looks running and has no owner, interrupt it."""
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        if chat is None:
            return False
        params = _params(chat.params)
        development = params.get("development") if isinstance(params.get("development"), dict) else {}
        execution = development.get("execution") if isinstance(development.get("execution"), dict) else {}
        status = str(execution.get("status") or "").strip().lower()
        if status not in _OPEN and params.get("active_turn_chat_row_id") is None:
            return False
        proof = thread_owner_proof(int(chat.id), execution)
        if owner_is_live(proof):
            return False
    result = reconcile_stale_owners(reason=reason)
    return bool(result.get("threads"))

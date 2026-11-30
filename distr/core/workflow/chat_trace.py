"""Persist workflow progress into the owning chat timeline."""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from distr.core.db.time import utc_now_naive
from distr.core.orchestrator_user_text import humanize_orchestrator_update

logger = logging.getLogger(__name__)
_ACTIVE_TURN = object()
# A workflow with no owning turn may only join the chat's active turn while
# that turn is fresh. On 11 Nov a clipboard turn stayed open for hours and
# unrelated bank-statement workflow reports were filed under it, so the chat
# showed "read from the clipboard" running five workflows.
ACTIVE_TURN_ATTACH_MAX_AGE_SEC = 10 * 60


def _active_turn_is_stale(chat_id: int, max_age_sec: int = ACTIVE_TURN_ATTACH_MAX_AGE_SEC) -> bool:
    try:
        from distr.core.chat_turns import _root_and_turn
        from distr.core.db import Chat, get_session

        with get_session() as db:
            _, active = _root_and_turn(db, int(chat_id), None)
            if active is None:
                return False
            row = db.get(Chat, int(active))
            created = getattr(row, "created_date", None) if row is not None else None
            if created is None:
                return False
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - created).total_seconds() > max_age_sec
    except Exception:
        logger.debug("active turn age check failed", exc_info=True)
        return False


def _preview(text: Optional[str], limit: int = 420) -> str:
    if not text:
        return ""
    one_line = " ".join(str(text).split())
    if len(one_line) <= limit:
        return one_line
    return one_line[: limit - 3] + "..."


def _load_params(raw: Optional[str]) -> Dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _positive_id(value: Any) -> Optional[int]:
    try:
        number = int(value) if type(value) in (int, str) else 0
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _resolve_chat_id(db, run, run_data: dict) -> Optional[int]:
    from distr.core.db import Chat
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.workflow import DevelopmentWorkItem

    saved_chat_id = _positive_id(run.chat_id)
    legacy_chat_id = _positive_id(run_data.get("chat_id"))
    if saved_chat_id and legacy_chat_id and saved_chat_id != legacy_chat_id:
        return None
    chat_id = saved_chat_id or legacy_chat_id
    project_id = _positive_id(run_data.get("project_id"))
    if chat_id is None and run.ticket_id is not None:
        ticket = db.get(KanbanTicket, run.ticket_id)
        if not ticket:
            return None
        chat_id = _positive_id(ticket.source_chat_id)
        if project_id is None:
            project_id = _positive_id(ticket.linked_project_id)
            if project_id is None:
                lane = db.get(KanbanLane, ticket.lane_id)
                board = db.get(KanbanBoard, lane.board_id) if lane else None
                project_id = _positive_id(board.default_project_id) if board else None
    if chat_id is None:
        chat_id = _positive_id(getattr(run.workflow, "chat_id", None))
    root = db.get(Chat, chat_id) if chat_id is not None else None
    if not root or root.parent_id is not None:
        return None
    if project_id is not None and root.project_id != project_id:
        return None
    owner = db.query(DevelopmentWorkItem).filter_by(chat_id=root.id).first()
    if owner and run.ticket_id is not None and owner.local_ticket_id != run.ticket_id:
        return None
    return int(root.id)


def record_chat_workflow_event(
    chat_id: int,
    event_type: str,
    *,
    status: str = "running",
    workflow_id: Optional[int] = None,
    workflow_name: Optional[str] = None,
    run_id: Optional[int] = None,
    step_id: Optional[int] = None,
    step_name: Optional[str] = None,
    summary: Optional[str] = None,
    phase: Optional[str] = None,
    agent_activity: Optional[Dict[str, Any]] = None,
    limit: int = 300,
    turn_id: Any = _ACTIVE_TURN,
) -> Optional[Dict[str, Any]]:
    """Append a workflow-style action card to Chat.params and emit a live UI signal."""
    try:
        from distr.core.db import Chat, get_session

        now = datetime.now(timezone.utc).isoformat()
        resolved_chat_id = int(chat_id)
        with get_session() as db:
            chat = db.query(Chat).filter(Chat.id == resolved_chat_id).first()
            if not chat:
                return None
            payload = {
                "id": f"workflow-{run_id or 'chat'}-{event_type}-{step_id or 'run'}-{now}",
                "event": "workflow_event",
                "chat_id": resolved_chat_id,
                "type": event_type,
                "status": (status or "running").lower(),
                "timestamp": now,
                "summary": _preview(summary),
            }
            if workflow_id is not None:
                payload["workflow_id"] = int(workflow_id)
            if workflow_name:
                payload["workflow_name"] = workflow_name
            if run_id is not None:
                payload["run_id"] = int(run_id)
            if turn_id is not _ACTIVE_TURN and turn_id is not None:
                from distr.core.chat_turns import _root_and_turn

                _, turn_id = _root_and_turn(db, resolved_chat_id, turn_id)
                if turn_id and turn_id != resolved_chat_id:
                    payload["turn_id"] = turn_id
                else:
                    turn_id = None
            if phase:
                payload["phase"] = phase
            if step_id is not None:
                payload["step_id"] = int(step_id)
            if step_name:
                payload["step_name"] = _preview(step_name, 160)
            if isinstance(agent_activity, dict) and agent_activity:
                payload["agent_activity"] = agent_activity

            terminal_receipt = {"status": status}
            if run_id is not None and event_type in {"run_completed", "run_failed"}:
                from distr.core.db.workflow import AutoWorkflowRun
                run = db.get(AutoWorkflowRun, int(run_id))
                if run is not None:
                    data = _load_params(run.run_data)
                    terminal_receipt = data.get("terminal_receipt") or {"status": run.status, "cancel_source": data.get("cancel_source")}
            params = _load_params(chat.params)
            events = params.get("workflow_events")
            if not isinstance(events, list):
                events = []
            events.append(payload)
            params["workflow_events"] = events[-limit:]
            chat.params = json.dumps(params)
            chat.modified_date = utc_now_naive()
            db.commit()

        # Keep workflow milestones in history for the owning agent without
        # interrupting the user's ordinary conversation.
        visible_milestones = {
            "started": "The workflow started and is preparing the first phase.",
            "resumed": "The workflow resumed and dispatched the next phase to the selected worker.",
            "waiting": "The workflow is waiting for a decision or clarification. Details are in the ticket activity.",
            "restart_recovery_available": "The workflow was interrupted and is waiting to be resumed from its saved checkpoint.",
            "run_completed": "The workflow completed. The ticket now contains the recorded result and audit evidence.",
            "run_failed": "The workflow stopped before completion. The ticket activity contains the verified cause and next action.",
        }
        if event_type in visible_milestones:
            try:
                from distr.core.chat import ChatService

                ChatService.append_assistant_notice(
                    resolved_chat_id,
                    humanize_orchestrator_update(visible_milestones[event_type],
                        terminal_receipt=terminal_receipt if event_type in {"run_completed", "run_failed"} else None),
                    hidden=True,
                )
            except Exception:
                logger.debug("visible workflow milestone projection failed", exc_info=True)

        # Project workflow/worker progress into the same durable turn ledger as
        # ordinary chat tools. Legacy workflow cards remain persisted for one
        # compatibility release, but new clients read this unified lifecycle.
        try:
            from distr.core.chat_turns import find_running_tool_event, finish_tool, start_tool

            activity_key = f"workflow:{run_id or workflow_id or 'chat'}:{step_id or 'run'}"
            terminal_statuses = {"completed", "passed", "failed", "cancelled", "skipped"}
            normalized_status = (status or "running").lower()
            if turn_id is _ACTIVE_TURN and _active_turn_is_stale(resolved_chat_id):
                turn_id = None  # not launched by the current request: keep it off that turn
            turn_scope = None if turn_id is _ACTIVE_TURN else turn_id
            existing_event_id = find_running_tool_event(resolved_chat_id, activity_key, turn_id=turn_scope) if turn_id is not None else None
            title = step_name or workflow_name or "Workflow"
            metadata = {
                "tool_name": activity_key,
                "workflow_id": workflow_id,
                "workflow_name": workflow_name,
                "run_id": run_id,
                "step_id": step_id,
                "phase": phase,
                "source": "workflow",
            }
            if turn_id is None:
                pass  # A run launched without a turn must not attach to a later prompt.
            elif existing_event_id is None and normalized_status not in terminal_statuses:
                start_tool(
                    resolved_chat_id,
                    activity_key,
                    turn_id=turn_scope,
                    title=title,
                    summary=summary or "Workflow step running…",
                    metadata=metadata,
                )
            elif existing_event_id is not None and normalized_status in terminal_statuses:
                finish_tool(
                    existing_event_id,
                    success=normalized_status in {"completed", "passed", "skipped"},
                    summary=summary or normalized_status.title(),
                    metadata=metadata,
                )
            elif existing_event_id is None and normalized_status in terminal_statuses:
                created_id, _, _ = start_tool(
                    resolved_chat_id,
                    activity_key,
                    turn_id=turn_scope,
                    title=title,
                    summary="Workflow activity recorded.",
                    metadata=metadata,
                )
                if created_id:
                    finish_tool(
                        created_id,
                        success=normalized_status in {"completed", "passed", "skipped"},
                        summary=summary or normalized_status.title(),
                        metadata=metadata,
                    )
        except Exception:
            logger.debug("durable workflow turn projection failed", exc_info=True)

        try:
            from distr.core.signals import signal_manager

            signal_manager.workflow_event.emit(payload)
        except Exception:
            logger.debug("workflow_event signal emit failed", exc_info=True)
        return payload
    except Exception:
        logger.debug("record_chat_workflow_event failed", exc_info=True)
        return None


def record_workflow_chat_event(
    run_id: int,
    event_type: str,
    *,
    status: str = "running",
    step_id: Optional[int] = None,
    step_name: Optional[str] = None,
    summary: Optional[str] = None,
    phase: Optional[str] = None,
    agent_activity: Optional[Dict[str, Any]] = None,
    limit: int = 300,
) -> Optional[Dict[str, Any]]:
    """Append a workflow event to the owning chat timeline."""
    from distr.core.telegram_run_record import record_run_update
    record_run_update(run_id=run_id, event_type=event_type, status=status, summary=summary or "")
    try:
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflowRun

        with get_session() as db:
            run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
            if not run:
                return None
            workflow = run.workflow
            run_data = _load_params(run.run_data)
            chat_id = _resolve_chat_id(db, run, run_data)
            if not chat_id:
                return None
            workflow_id = int(run.workflow_id)
            workflow_name = getattr(workflow, "name", None) or f"Workflow {workflow_id}"
            turn_id = _positive_id(run_data["development_turn_id"]) if "development_turn_id" in run_data else _ACTIVE_TURN
        return record_chat_workflow_event(
            int(chat_id),
            event_type,
            status=status,
            workflow_id=workflow_id,
            workflow_name=workflow_name,
            run_id=int(run_id),
            step_id=step_id,
            step_name=step_name,
            summary=summary,
            phase=phase,
            agent_activity=agent_activity,
            limit=limit,
            turn_id=turn_id,
        )
    except Exception:
        logger.debug("record_workflow_chat_event failed", exc_info=True)
        return None

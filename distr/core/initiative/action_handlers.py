"""Shared Initiative action execution.

Used both by the live Initiative service and by approved draft payloads so an
approval from the settings UI runs the same code path as an auto-executed action.
"""

from __future__ import annotations

import asyncio
from typing import Any


def _moved_tickets_message(count: int, target_lane_name: str) -> str:
    noun = "ticket" if int(count or 0) == 1 else "tickets"
    return f"Moved {int(count or 0)} {noun} to {target_lane_name}"


def execute_initiative_action(
    *,
    action_type: str,
    description: str,
    payload: dict[str, Any] | None,
    draft: str = "",
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    settings = settings or {}
    if action_type == "ticket_lane_move":
        return move_tickets(payload)
    if action_type == "workflow_start":
        _require(settings, "initiative_allow_routine_tasks", "routine task execution is disabled")
        _require(settings, "initiative_allow_workflow_start", "workflow starts are disabled")
        return start_ticket_workflows(payload)
    if action_type == "development_thread_control":
        _require(settings, "initiative_allow_routine_tasks", "development thread control is disabled")
        return control_development_thread(payload)
    if action_type == "project_cli_task":
        _require(settings, "initiative_allow_routine_tasks", "routine task execution is disabled")
        _require(settings, "initiative_allow_project_cli", "project CLI execution is disabled")
        return run_project_cli_tasks(payload)
    if action_type == "routine_task":
        _require(settings, "initiative_allow_routine_tasks", "routine task execution is disabled")
        return run_routine_task(payload, description=description, draft=draft)
    if action_type == "jira_intake":
        return run_jira_intake_from_initiative(payload, settings=settings)
    return {
        "success": True,
        "message": description or f"{action_type} acknowledged",
        "details": {"action_type": action_type, "draft": draft},
    }


def run_routine_task(
    payload: dict[str, Any],
    *,
    description: str = "",
    draft: str = "",
) -> dict[str, Any]:
    """Run an approved routine_task: start a workflow or create a ticket."""
    runner_type = str((payload or {}).get("runner_type") or "").strip().lower()
    if runner_type == "workflow" or (not runner_type and (payload or {}).get("workflow_id")):
        return start_ticket_workflows(payload)
    if runner_type == "kanban" or (payload or {}).get("board_id"):
        return create_initiative_ticket(payload, description=description, draft=draft)
    return {
        "success": True,
        "message": description or "routine task acknowledged",
        "details": {"action_type": "routine_task", "draft": draft},
    }


def create_initiative_ticket(
    payload: dict[str, Any],
    *,
    description: str = "",
    draft: str = "",
) -> dict[str, Any]:
    """Create a Kanban ticket from an approved Initiative routine_task payload."""
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

    payload = payload or {}
    board_id = payload.get("board_id")
    lane_name = payload.get("lane", "Backlog")
    title = payload.get("title") or description
    ticket_description = payload.get("description") or draft or ""

    with get_session() as session:
        if not board_id:
            board = session.query(KanbanBoard).first()
            board_id = board.id if board else None
        if not board_id:
            raise ValueError("No board is available to create this ticket")
        lane = (
            session.query(KanbanLane)
            .filter(KanbanLane.board_id == int(board_id), KanbanLane.name.ilike(f"%{lane_name}%"))
            .first()
        )
        if not lane:
            lane = (
                session.query(KanbanLane)
                .filter(KanbanLane.board_id == int(board_id))
                .order_by(KanbanLane.position)
                .first()
            )
        if not lane:
            raise ValueError("No lane is available on that board")
        max_pos = max((t.position for t in lane.tickets), default=-1)
        ticket = KanbanTicket(
            lane_id=lane.id,
            title=str(title)[:200],
            description=str(ticket_description)[:2000],
            position=max_pos + 1,
        )
        session.add(ticket)
        session.commit()
        session.refresh(ticket)
        return {
            "success": True,
            "message": f"Created ticket: {ticket.title}",
            "details": {"ticket_id": ticket.id, "lane_id": lane.id, "board_id": int(board_id)},
        }


def run_jira_intake_from_initiative(
    payload: dict[str, Any],
    *,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Stage Jira notification keys on their Jira boards or an explicit destination."""
    from distr.core.db import get_session
    from distr.core.kanban.jira_intake import (
        load_jira_account,
        resolve_automatic_jira_routes,
        run_jira_morning_intake,
    )
    from distr.core.kanban.ticket_audit import append_ticket_audit_entry

    settings = settings or {}
    keys = payload.get("issue_keys") or []
    if not isinstance(keys, list):
        keys = []
    keys = [str(k).strip().upper() for k in keys if str(k).strip()]
    if not keys:
        return {"success": True, "message": "No new Jira keys to stage", "created": []}

    board_id = int(payload.get("board_id") or 0)
    if board_id:
        batches = {board_id: run_jira_morning_intake(board_id=board_id, keys=keys, notify=True)}
        skipped, unrouted = [], []
    else:
        account = load_jira_account()
        routes, skipped, unrouted = (
            resolve_automatic_jira_routes(keys, account) if account else ({}, [], keys)
        )
        batches = {
            destination: run_jira_morning_intake(
                board_id=destination, keys=issue_keys, acct=account, notify=True,
            )
            for destination, issue_keys in routes.items()
        }
    created = [row for batch in batches.values() for row in batch.get("created", [])]
    skipped.extend(key for batch in batches.values() for key in batch.get("skipped", []))
    if created:
        with get_session() as session:
            for destination, batch in batches.items():
                for row in batch.get("created", []):
                    append_ticket_audit_entry(
                        session,
                        ticket_id=int(row["id"]),
                        run_id=None,
                        step_id=None,
                        step_result_id=None,
                        execution_lane="initiative",
                        status="completed",
                        final_verdict="jira_intake_staged",
                        summary=f"Staged from Jira intake {row.get('external_id') or row.get('key')}",
                        details=f"board_id={destination}; keys={batch.get('keys', keys)}",
                    )
            session.commit()
    message = f"Staged {len(created)} Jira ticket(s)." if created else "No Jira tickets were staged."
    if unrouted:
        message += f" Jira keys needing a board: {', '.join(unrouted)}."
    return {
        "success": True,
        "message": message,
        "board_id": board_id or None,
        "created": created,
        "skipped": skipped,
        "unrouted": unrouted,
        "result": batches[board_id] if board_id else {"batches": batches},
    }


def _ticket_has_running_session_and_timer(session, ticket):
    from sqlalchemy import case, func

    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.db.time import utc_now_naive
    from distr.core.db.workflow import DevelopmentWorkItem

    project_id = ticket.linked_project_id or ticket.lane.board.default_project_id
    if not project_id:
        return False
    packet = ProjectExecutionSession.input_packet
    valid_packet = case((func.json_valid(packet), packet), else_="{}")
    now = utc_now_naive()
    return session.query(ProjectExecutionSession.id).join(
        DevelopmentWorkItem, DevelopmentWorkItem.chat_id == func.json_extract(valid_packet, "$.chat_id")
    ).filter(
        ProjectExecutionSession.ticket_id == ticket.id,
        ProjectExecutionSession.project_id == project_id,
        ProjectExecutionSession.status == "running",
        ProjectExecutionSession.completed_at.is_(None),
        DevelopmentWorkItem.local_ticket_id == ticket.id,
        DevelopmentWorkItem.project_id == project_id,
        DevelopmentWorkItem.time_paused.is_(False),
        DevelopmentWorkItem.time_started_at < now,
    ).first() is not None


def move_tickets(payload: dict[str, Any]) -> dict[str, Any]:
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanLane, KanbanTicket
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane, require_automation_lane
    from distr.core.kanban.ticket_audit import append_ticket_audit_entry

    board_id = int(payload.get("board_id") or 0)
    target_lane_name = require_automation_lane(
        payload.get("target_lane") or payload.get("lane") or ""
    )
    ticket_ids = _ticket_ids(payload)
    if not board_id or not target_lane_name or not ticket_ids:
        raise ValueError("ticket lane move requires board_id, target_lane, and ticket_ids")

    moved: list[int] = []
    blocked: list[int] = []
    with get_session() as session:
        for ticket_id in ticket_ids:
            ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
            if not ticket or not ticket.lane or ticket.lane.board_id != board_id:
                continue
            if target_lane_name == "In Progress" and not _ticket_has_running_session_and_timer(session, ticket):
                blocked.append(ticket.id)
                continue
            changed = move_ticket_to_delivery_lane(session, ticket.id, target_lane_name)
            if not changed:
                continue
            moved.append(ticket.id)
            current_lane = session.query(KanbanLane).filter(KanbanLane.id == ticket.lane_id).first()
            append_ticket_audit_entry(
                session,
                ticket_id=ticket.id,
                run_id=None,
                step_id=None,
                step_result_id=None,
                execution_lane="initiative",
                status="completed",
                final_verdict="moved",
                summary=f"Initiative moved ticket to {current_lane.name if current_lane else target_lane_name}",
                details=f"Payload: {payload}",
            )
        session.commit()
    if moved:
        try:
            from distr.gui.web.kanban_events import increment_kanban_updated

            increment_kanban_updated(
                board_id,
                event_type="ticket_lane_move",
                payload={
                    "board_id": board_id,
                    "ticket_ids": moved,
                    "target_lane": target_lane_name,
                },
            )
        except Exception:
            pass
    message = _moved_tickets_message(len(moved), target_lane_name)
    if blocked:
        blocked_message = "Still queued for a live session and advancing timer: " + ", ".join(
            f"#{ticket_id}" for ticket_id in blocked
        )
        message = f"{message}. {blocked_message}" if moved else blocked_message
    return {"success": not blocked, "message": message, "ticket_ids": moved, "blocked_ticket_ids": blocked}


def start_ticket_workflows(payload: dict[str, Any]) -> dict[str, Any]:
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanTicket
    from distr.core.workflow.work_dispatch import dispatch_work_item

    ticket_ids = _ticket_ids(payload)
    workflow_id = payload.get("workflow_id")
    started: list[dict[str, Any]] = []
    if not ticket_ids and workflow_id:
        result = dispatch_work_item(
            workflow_id=int(workflow_id),
            context="Started by Initiative",
            source_type="initiative",
            source_ref=str(payload.get("action_id") or payload.get("request_uid") or "").strip() or None,
            dispatch_async=True,
            _session_provider=get_session,
        )
        return {
            "success": "error" not in result,
            "message": "Started workflow in Development",
            "result": result,
            "chat_id": result.get("chat_id"),
            "development_url": result.get("development_url"),
        }

    pending: list[dict[str, Any]] = []
    with get_session() as session:
        for ticket_id in ticket_ids:
            ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
            if not ticket:
                continue
            board = ticket.lane.board if ticket.lane else None
            wid = int(ticket.linked_workflow_id or (board.default_workflow_id if board else 0) or 0)
            if not wid:
                continue
            context = _ticket_workflow_context(session, ticket_id, board)
            pending.append({
                "ticket_id": int(ticket_id),
                "workflow_id": wid,
                "context": context,
                "board_id": int(board.id) if board else None,
                "ticket_title": ticket.title or "",
            })

    errors: list[dict[str, Any]] = []
    for item in pending:
        result = dispatch_work_item(
            workflow_id=item["workflow_id"],
            context=item["context"],
            board_id=item["board_id"],
            ticket_id=item["ticket_id"],
            title=item["ticket_title"],
            source_type="initiative",
            source_ref=str(payload.get("action_id") or payload.get("request_uid") or "").strip() or None,
            run_metadata={
                    "source_type": "initiative",
                    "board_id": item["board_id"],
                    "ticket_id": item["ticket_id"],
                    "ticket_title": item["ticket_title"],
                    "phase": "planning",
            },
            dispatch_async=True,
            _session_provider=get_session,
        )
        record = {"ticket_id": item["ticket_id"], "workflow_id": item["workflow_id"], "result": result}
        if result.get("error"):
            errors.append(record)
        else:
            started.append(record)
    return {
        "success": bool(started),
        "message": f"Started {len(started)} workflow run(s) in Development",
        "started": started,
        "errors": errors,
    }


def control_development_thread(payload: dict[str, Any]) -> dict[str, Any]:
    """Apply an approved Initiative action to one durable Development thread."""
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_control import (
        archive_thread,
        dispatch_command,
        enqueue_command,
        update_thread_controls,
    )
    from distr.core.workflow.development_threads import (
        development_thread_metadata,
        ensure_development_thread,
        rebind_development_thread,
    )

    operation = str(payload.get("operation") or "steer").strip().lower()
    chat_id = int(payload.get("chat_id") or 0)
    if operation == "create":
        workflow_id = int(payload.get("workflow_id") or 0)
        if not workflow_id:
            raise ValueError("workflow_id is required to create a Development thread")
        chat_id = ensure_development_thread(
            workflow_id=workflow_id,
            title=str(payload.get("title") or "Initiative development work").strip(),
            project_id=int(payload["project_id"]) if payload.get("project_id") is not None else None,
            ticket_id=int(payload["ticket_id"]) if payload.get("ticket_id") is not None else None,
            starting_question=str(payload.get("instruction") or "").strip() or None,
            source_type="initiative",
            source_ref=str(payload.get("action_id") or payload.get("request_uid") or "").strip() or None,
        )
        return {"success": True, "message": f"Created Development thread #{chat_id}", "chat_id": chat_id, "development_url": f"/development/threads/{chat_id}/"}
    if not chat_id:
        raise ValueError("chat_id is required for Development thread control")
    if operation == "steer":
        command = enqueue_command(
            chat_id,
            str(payload.get("instruction") or payload.get("message") or ""),
            source="initiative",
            source_ref=str(payload.get("action_id") or payload.get("request_uid") or ""),
        )
        delivery = dispatch_command(int(command["id"]))
        return {"success": True, "message": f"Development thread #{chat_id} accepted the instruction", "chat_id": chat_id, "delivery": delivery}
    if operation in {"archive", "remove", "unarchive"}:
        result = archive_thread(chat_id, archived=operation != "unarchive")
        return {"success": True, "message": f"Development thread #{chat_id} {'archived' if result['archived'] else 'restored'}", **result}
    if operation in {"pin", "unpin"}:
        controls = update_thread_controls(chat_id, pinned=operation == "pin")
        return {"success": True, "message": f"Development thread #{chat_id} updated", "chat_id": chat_id, "controls": controls}
    if operation == "edit":
        with get_session() as db:
            chat = db.get(Chat, chat_id)
            if chat is None or chat.parent_id is not None:
                raise ValueError("Development thread not found")
            metadata = development_thread_metadata(chat)
            current_title = chat.title or "Development"
            current_project_id = chat.project_id
        result = rebind_development_thread(
            chat_id,
            title=str(payload.get("title") or current_title).strip(),
            project_id=int(payload["project_id"]) if payload.get("project_id") is not None else current_project_id,
            board_key=payload.get("board_key", metadata.get("board_key")),
            board_provider=payload.get("board_provider", metadata.get("board_provider")),
            ticket_id=int(payload["ticket_id"]) if payload.get("ticket_id") is not None else metadata.get("ticket_id"),
            board_ticket_key=payload.get("board_ticket_key", metadata.get("board_ticket_key")),
            board_ticket_title=payload.get("board_ticket_title", metadata.get("board_ticket_title")),
            board_ticket_lane=payload.get("board_ticket_lane", metadata.get("board_ticket_lane")),
            permission_profile=payload.get("permission_profile"),
            remote_continuation=payload.get("remote_continuation"),
        )
        return {"success": True, "message": f"Development thread #{chat_id} updated", **result}
    raise ValueError(f"Unsupported Development thread operation: {operation}")


def run_project_cli_tasks(payload: dict[str, Any]) -> dict[str, Any]:
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane
    from distr.core.kanban.ticket_audit import append_ticket_audit_entry
    from distr.core.kanban.ticket_cli_context import build_kanban_ticket_cli_instruction
    from distr.core.project_cli_backends import run_project_task

    ticket_ids = _ticket_ids(payload)
    if not ticket_ids:
        raise ValueError("project CLI task requires ticket_ids")

    results: list[dict[str, Any]] = []
    with get_session() as session:
        for ticket_id in ticket_ids:
            ticket = session.query(KanbanTicket).filter(KanbanTicket.id == ticket_id).first()
            if not ticket:
                continue
            board = ticket.lane.board if ticket.lane else None
            project_id = int(ticket.linked_project_id or payload.get("project_id") or (board.default_project_id if board else 0) or 0)
            project = session.query(Project).filter(Project.id == project_id).first() if project_id else None
            if not project:
                results.append({"ticket_id": ticket_id, "success": False, "error": "No linked project"})
                continue
            # Direct CLI work follows the same human-visible lifecycle as a
            # workflow run. Commit before invoking the worker so the web UI
            # can show that execution actually started while a slow model is
            # still loading or working. A failed worker deliberately remains
            # In Progress; only successful, evidenced work advances to QA.
            moved_to_progress = move_ticket_to_delivery_lane(
                session,
                ticket_id,
                "In Progress",
            )
            if moved_to_progress:
                append_ticket_audit_entry(
                    session,
                    ticket_id=ticket_id,
                    run_id=None,
                    step_id=None,
                    step_result_id=None,
                    execution_lane="cli",
                    status="running",
                    final_verdict="started",
                    summary="Project CLI execution started; ticket moved to In Progress",
                    details="The ticket remains visible in In Progress until the worker returns.",
                )
                session.commit()
                _publish_ticket_lane_change(board, ticket_id, "In Progress")
            instruction = build_kanban_ticket_cli_instruction(
                session,
                ticket_id,
                project_name=project.name or "",
                project_folder=project.folder_location or "",
                project_id=project.id,
            )
            from distr.core.orchestrator_routing import resolve_execution_route
            from distr.core.project_cli_backends.policy_manager import _counts_as_model_health_failure

            required_capabilities = ["code", "files"]
            attempts: list[dict[str, Any]] = []
            result_dict: dict[str, Any] = {}
            # Auto gets one bounded free/local recovery after a route or
            # completion-contract failure. The failed execution certification
            # is persisted synchronously, so resolving again selects a different
            # model without hard-coding provider order here.
            for attempt_number in range(1, 3):
                decision = resolve_execution_route(
                    project=project,
                    ticket=ticket,
                    board=board,
                    emit_event=True,
                )
                route = decision.to_route_dict()
                result = _run_async(run_project_task(
                    project,
                    instruction,
                    audit_id=None,
                    origin="initiative",
                    ticket_id=ticket_id,
                    ticket_complexity=route["complexity"],
                    backend_id_override=route["backend"],
                    model_override=route["model"],
                    codex_reasoning_effort_override=route.get("codex_reasoning_effort"),
                    codex_service_tier_override=route.get("codex_service_tier"),
                    adapter_options={
                        "model_provider": route.get("model_provider") or "",
                        "required_capabilities": required_capabilities,
                        "task_intent": (route.get("task_profile") or {}).get("intent") or "implementation",
                        "skills": list(route.get("skills") or []),
                        "mutation_expected": True,
                    },
                ))
                result_dict = _validated_direct_result(result)
                attempts.append({
                    "attempt": attempt_number,
                    "backend": route.get("backend"),
                    "provider": route.get("model_provider"),
                    "model": route.get("model"),
                    "source": route.get("source"),
                    "success": bool(result_dict.get("success")),
                    "error": str(result_dict.get("error") or "")[:1000],
                    "execution_session_id": result_dict.get("execution_session_id"),
                })
                if result_dict.get("success") or route.get("requires_approval"):
                    break
                failure = str(result_dict.get("error") or result_dict.get("output") or "")
                completion_failure = any(marker in failure.lower() for marker in (
                    "claimed success without",
                    "no assistant text",
                    "completion report",
                ))
                if not (_counts_as_model_health_failure(failure) or completion_failure):
                    break
            result_dict["attempts"] = attempts
            append_ticket_audit_entry(
                session,
                ticket_id=ticket_id,
                run_id=None,
                step_id=None,
                step_result_id=None,
                execution_lane="cli",
                status="completed" if result_dict.get("success") else "failed",
                final_verdict="completed" if result_dict.get("success") else "failed",
                summary=f"Initiative sent ticket to {result_dict.get('engine') or result_dict.get('backend_id') or 'project CLI'}",
                details=(result_dict.get("output") or result_dict.get("error") or "")[:8000],
            )
            if result_dict.get("success"):
                try:
                    moved_to_qa = move_ticket_to_delivery_lane(session, ticket_id, "QA")
                except ValueError:
                    # A human may have moved the ticket while the worker was
                    # running. Preserve that decision and retain worker success.
                    moved_to_qa = False
                if moved_to_qa:
                    append_ticket_audit_entry(
                        session,
                        ticket_id=ticket_id,
                        run_id=None,
                        step_id=None,
                        step_result_id=None,
                        execution_lane="cli",
                        status="waiting",
                        final_verdict="awaiting_human_acceptance",
                        summary="Project CLI execution passed; ticket moved to QA",
                        details="A human must verify the result and move the ticket to Complete.",
                    )
                    session.commit()
                    _publish_ticket_lane_change(board, ticket_id, "QA")
                else:
                    result_dict.update(worker_success=True, success=False, status="awaiting_validation")
            results.append({
                "ticket_id": ticket_id,
                "title": str(ticket.title or "").strip(),
                "lane": str(getattr(getattr(ticket, "lane", None), "name", "") or ""),
                **result_dict,
            })
        session.commit()
    return {
        "success": any(r.get("success") for r in results),
        "message": _direct_execution_message(results),
        "results": results,
    }


def _direct_execution_message(results: list[dict[str, Any]]) -> str:
    """Return a user-facing outcome suitable for chat, Telegram, and TTS."""
    if not results:
        return "I could not find a linked project ticket to work on."
    if len(results) > 1:
        completed = sum(1 for item in results if item.get("success"))
        pending = sum(item.get("status") == "awaiting_validation" for item in results)
        if pending:
            return f"Ready in QA: {completed} of {len(results)}. Worker results awaiting independent validation: {pending}."
        if completed == len(results):
            return f"Completed all {completed} requested changes. They are waiting in QA for your review."
        return (
            f"Completed {completed} of {len(results)} requested changes. "
            "The unfinished work remains In Progress with its blocker attached."
        )
    item = results[0]
    title = str(item.get("title") or "the requested change").strip()
    if item.get("status") == "awaiting_validation":
        return f"The worker finished “{title}”. Its result is awaiting independent validation."
    if item.get("success"):
        return f"Completed “{title}”. It is waiting in QA for your review."
    blocker = str(item.get("error") or item.get("output") or "The worker did not return usable evidence.").strip()
    blocker = blocker.splitlines()[0][:240]
    return f"I could not complete “{title}”. It remains In Progress. {blocker}"


def _validated_direct_result(result: Any) -> dict[str, Any]:
    """Compatibility guard for adapters/tests not yet enforcing the registry contract."""
    result_dict = result.to_dict() if hasattr(result, "to_dict") else dict(result)
    if not result_dict.get("success"):
        return result_dict
    workspace_delta = (
        result_dict.get("workspace_state_delta")
        if isinstance(result_dict.get("workspace_state_delta"), dict)
        else {}
    )
    memory_delta = (
        result_dict.get("memory_delta")
        if isinstance(result_dict.get("memory_delta"), dict)
        else {}
    )
    report_text = str(
        result_dict.get("output") or result_dict.get("summary") or ""
    ).strip()
    changed_files = list(memory_delta.get("changed_files") or [])
    artifacts = list(result_dict.get("artifacts") or [])
    mutation_observed = bool(
        workspace_delta.get("changed") or changed_files or artifacts
    )
    if report_text and mutation_observed:
        return result_dict
    missing = []
    if not report_text:
        missing.append("a non-empty completion report")
    if not mutation_observed:
        missing.append("a project workspace change or artifact")
    result_dict["success"] = False
    result_dict["error"] = "Worker claimed success without " + " and ".join(missing) + "."
    try:
        from distr.core.kanban.project_execution import complete_execution_session

        complete_execution_session(
            result_dict.get("execution_session_id"),
            success=False,
            output_packet=result_dict,
            error=result_dict["error"],
        )
    except Exception:
        pass
    return result_dict


def _publish_ticket_lane_change(board: Any, ticket_id: int, lane_name: str) -> None:
    """Best-effort refresh signal for lifecycle changes made outside workflows."""
    board_id = int(getattr(board, "id", 0) or 0)
    if not board_id:
        return
    try:
        from distr.gui.web.kanban_events import increment_kanban_updated

        increment_kanban_updated(
            board_id,
            event_type="ticket_lane_move",
            payload={
                "board_id": board_id,
                "ticket_ids": [int(ticket_id)],
                "target_lane": lane_name,
                "source": "project_cli",
            },
        )
    except Exception:
        pass


def _ticket_workflow_context(session: Any, ticket_id: int, board: Any) -> str:
    try:
        from distr.core.kanban.ticket_workflow_brief import (
            build_ticket_workflow_brief,
            render_ticket_workflow_brief,
        )

        project_id = None
        project_name = None
        project_folder = None
        ticket = session.query(__import__("distr.core.db.kanban", fromlist=["KanbanTicket"]).KanbanTicket).filter_by(id=ticket_id).first()
        if ticket:
            project_id = ticket.linked_project_id or (board.default_project_id if board else None)
        if project_id:
            from distr.core.db.projects import Project

            project = session.query(Project).filter(Project.id == project_id).first()
            if project:
                project_name = project.name
                project_folder = project.folder_location
        brief = build_ticket_workflow_brief(
            session,
            ticket_id,
            board_id=board.id if board else None,
            board_name=board.name if board else "",
            project_id=project_id,
            project_name=project_name,
            project_folder=project_folder,
        )
        return render_ticket_workflow_brief(brief)
    except Exception:
        ticket = session.query(__import__("distr.core.db.kanban", fromlist=["KanbanTicket"]).KanbanTicket).filter_by(id=ticket_id).first()
        if not ticket:
            return f"Ticket #{ticket_id}"
        description = (ticket.description or "").strip()
        return f"Ticket: {ticket.title}\n\nDescription: {description}" if description else f"Ticket: {ticket.title}"


def _ticket_ids(payload: dict[str, Any]) -> list[int]:
    raw = payload.get("ticket_ids")
    if raw is None and payload.get("ticket_id") is not None:
        raw = [payload.get("ticket_id")]
    if not isinstance(raw, (list, tuple)):
        return []
    out: list[int] = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    return out


def _require(settings: dict[str, Any], key: str, message: str) -> None:
    if not bool(settings.get(key, False)):
        raise PermissionError(message)


def _run_async(awaitable: Any) -> Any:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable)
    # Called from an async route or bot handler (e.g. approving a "run this
    # ticket" proposal): run the task on its own loop in a worker thread
    # instead of failing the approval.
    import threading

    outcome: dict[str, Any] = {}

    def _worker() -> None:
        try:
            outcome["result"] = asyncio.run(awaitable)
        except BaseException as exc:  # re-raised in the caller
            outcome["error"] = exc

    thread = threading.Thread(target=_worker, name="decisions-project-cli-task", daemon=True)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("result")

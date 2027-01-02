"""Canonical thread-first dispatch for executable Development work."""

from __future__ import annotations

import logging
from typing import Any

from distr.core.db import get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
from distr.core.db.workflow import AutoWorkflow

logger = logging.getLogger(__name__)


class DevelopmentThreadPreparationError(RuntimeError):
    """Execution was stopped because its durable Development thread failed."""


def _board_scope(board: KanbanBoard | None) -> tuple[str | None, str | None]:
    if board is None:
        return None, None
    source = str(board.source or "database").strip().lower()
    if source in {"jira", "trello"} and str(board.external_board_id or "").strip():
        return source, f"{source}:{str(board.external_board_id).strip()}"
    return "local", f"decisions:{int(board.id)}"


def _resolve_scope(
    *,
    workflow_id: int,
    ticket_id: int | None,
    board_id: int | None,
    title: str | None,
    project_id: int | None,
    board_provider: str | None,
    board_key: str | None,
    board_ticket_key: str | None,
    board_ticket_title: str | None,
    board_ticket_lane: str | None,
    start_step_id: int | None = None,
    session_provider=None,
) -> dict[str, Any]:
    scope = {
        "title": str(title or "").strip(),
        "project_id": int(project_id) if project_id is not None else None,
        "board_id": int(board_id) if board_id is not None else None,
        "board_provider": str(board_provider or "").strip() or None,
        "board_key": str(board_key or "").strip() or None,
        "board_ticket_key": str(board_ticket_key or "").strip() or None,
        "board_ticket_title": str(board_ticket_title or "").strip() or None,
        "board_ticket_lane": str(board_ticket_lane or "").strip() or None,
    }
    with (session_provider or get_session)() as db:
        workflow = db.get(AutoWorkflow, int(workflow_id))
        if workflow is None:
            raise ValueError(f"Workflow #{workflow_id} was not found.")
        from distr.core.workflow.step_validator import WorkflowStartError, workflow_start_error
        error = workflow_start_error(workflow, start_step_id)
        if error:
            raise WorkflowStartError(error)
        if not scope["title"] and workflow is not None:
            scope["title"] = str(workflow.name or "").strip()
        if ticket_id is not None:
            ticket = db.get(KanbanTicket, int(ticket_id))
            if ticket is None:
                raise ValueError(f"Ticket #{ticket_id} was not found.")
            from distr.core.work_intake.service import ticket_execution_precondition_error
            error = ticket_execution_precondition_error(db, ticket_id)
            if error:
                raise ValueError(error)
            from distr.core.planning.prerequisites import require_plan_prerequisites
            require_plan_prerequisites(ticket.id, project_id=scope['project_id'],
                                       board_id=scope['board_id'], session=db)
            lane = db.get(KanbanLane, int(ticket.lane_id)) if ticket.lane_id else None
            board = db.get(KanbanBoard, int(lane.board_id)) if lane is not None else None
            provider, resolved_key = _board_scope(board)
            scope["board_id"] = int(board.id) if board is not None else scope["board_id"]
            scope["board_provider"] = scope["board_provider"] or provider
            scope["board_key"] = scope["board_key"] or resolved_key
            scope["board_ticket_key"] = scope["board_ticket_key"] or (
                str(ticket.external_id or "").strip() or str(int(ticket.id))
            )
            scope["board_ticket_title"] = scope["board_ticket_title"] or str(ticket.title or "").strip()
            scope["board_ticket_lane"] = scope["board_ticket_lane"] or (
                str(lane.name or "").strip() if lane is not None else None
            )
            scope["project_id"] = scope["project_id"] or (
                int(ticket.linked_project_id)
                if ticket.linked_project_id is not None
                else int(board.default_project_id)
                if board is not None and board.default_project_id is not None
                else None
            )
            scope["title"] = scope["title"] or str(ticket.title or "").strip()
    scope["title"] = scope["title"] or "Development work"
    return scope


def dispatch_work_item(
    *,
    workflow_id: int,
    chat_id: int | None = None,
    context: str = "",
    title: str | None = None,
    project_id: int | None = None,
    board_id: int | None = None,
    ticket_id: int | None = None,
    source_type: str = "web",
    source_ref: str | None = None,
    board_provider: str | None = None,
    board_key: str | None = None,
    board_ticket_key: str | None = None,
    board_ticket_title: str | None = None,
    board_ticket_lane: str | None = None,
    run_metadata: dict[str, Any] | None = None,
    start_step_id: int | None = None,
    event_queue: Any = None,
    dispatch_async: bool = False,
    save_prompt: bool = False,
    _session_provider=None,
    _inbox_launch_ref: str = "",
) -> dict[str, Any]:
    """Prepare the durable thread, then and only then start its workflow run."""
    from distr.core.workflow.development_threads import (
        DevelopmentThreadConflict,
        development_thread_metadata,
        development_identity_key,
        ensure_development_thread,
        mark_development_thread,
    )
    from distr.core.planning.prerequisites import PlanPrerequisiteError, execution_ticket_id
    from distr.core.workflow.ticket_dispatch import implicit_queue_ticket_error, ticket_group_scope_error
    from distr.core.workflow.step_validator import WorkflowStartError
    from distr.core.kanban.project_watchdog import WATCHDOG_SOURCE, watchdog_dispatch_error

    queue_metadata = run_metadata if isinstance(run_metadata, dict) else {}
    implicit_queue = source_type == "workflow_queue" and not queue_metadata.get("ticket_group_items")
    group_scope = queue_metadata.get("ticket_group_scope") if source_type in {"ticket_group", "workflow_queue"} else None
    group_scope = group_scope if isinstance(group_scope, dict) else None
    queued = implicit_queue or group_scope is not None
    queued_project = queue_metadata.get("project_id")

    def queue_scope_error(ticket):
        if implicit_queue:
            return implicit_queue_ticket_error(ticket, workflow_id, board_id, queued_project)
        if group_scope is not None:
            if group_scope.get("ticket_id") != ticket_id:
                return "The queued ticket identity changed."
            return ticket_group_scope_error(ticket, workflow_id, group_scope, automatic=source_type == "workflow_queue")
        return None

    def watchdog_error(db):
        if source_type == WATCHDOG_SOURCE:
            return watchdog_dispatch_error(
                db, ticket_id=ticket_id, board_id=board_id, workflow_id=workflow_id, project_id=project_id,
                scope=queue_metadata.get("watchdog_scope"),
            )
        return None

    try:
        if ticket_id is not None or chat_id is not None or queued:
            with (_session_provider or get_session)() as db:
                ticket_id = execution_ticket_id(ticket_id, chat_id=chat_id, session=db)
                error = watchdog_error(db)
                if error:
                    return {"success": False, "status": "blocked", "error": error}
                if queued:
                    ticket = db.get(KanbanTicket, ticket_id) if ticket_id is not None else None
                    error = queue_scope_error(ticket)
                    if error:
                        return {"status": "blocked", "error": error}

                if ticket_id is not None:
                    from distr.core.work_intake.service import ticket_execution_precondition_error
                    resumed_from = queue_metadata.get("resumed_from_run_id")
                    if not resumed_from and source_type in {"ticket_group", "ticket_send_to_workflow"}:
                        # An explicit ticket-group launch or owner send-to-workflow is a
                        # deliberate retry: if the newest run ended failed or cancelled, release it.
                        from distr.core.work_intake.service import latest_stopped_ticket_run_id
                        resumed_from = latest_stopped_ticket_run_id(db, ticket_id)
                    if resumed_from and not queued and source_type not in {"automation", "initiative"}:
                        # An explicit resume/retry in the thread (or ticket group) after the
                        # last run was cancelled or failed starts a fresh run instead of being refused.
                        from distr.core.work_intake.service import prepare_cancelled_ticket_retry
                        if prepare_cancelled_ticket_retry(db, ticket_id, resumed_from):
                            db.commit()
                    error = ticket_execution_precondition_error(db, ticket_id,
                        chat_id=chat_id if not queued and source_type not in {"automation", "initiative"} else None)
                    if isinstance(error, dict):
                        return error
                    if error:
                        return {"success": False, "status": "blocked", "error": error}

        scope = _resolve_scope(
            workflow_id=int(workflow_id),
            ticket_id=int(ticket_id) if ticket_id is not None else None,
            board_id=board_id,
            title=title,
            project_id=project_id,
            board_provider=board_provider,
            board_key=board_key,
            board_ticket_key=board_ticket_key,
            board_ticket_title=board_ticket_title,
            board_ticket_lane=board_ticket_lane,
            start_step_id=start_step_id,
            session_provider=_session_provider,
        )
    except (PlanPrerequisiteError, WorkflowStartError) as exc:
        return {'success':False, 'status':'blocked', 'error':str(exc)}
    if group_scope is not None and (
        group_scope.get("board_id", scope["board_id"]) != scope["board_id"]
        or group_scope.get("project_id", scope["project_id"]) != scope["project_id"]
    ):
        return {"status": "blocked", "error": "The queued launch does not match its selected board or project."}
    from distr.core.trust.gate import PolicyDenied
    from distr.core.workflow.canonical_execution import authorize_workflow

    try:
        authorization = authorize_workflow(
            workflow_id=int(workflow_id),
            context=str(context or ""),
            workflow_name=str(scope.get("title") or title or ""),
            project_id=scope.get("project_id"),
            thread_id=chat_id,
            ticket_id=ticket_id,
            source=str(source_type or "workflow"),
            source_ref=str(source_ref or ""),
            metadata=dict(run_metadata or {}) if isinstance(run_metadata, dict) else {},
            entry_point="work_dispatch.dispatch_work_item",
        )
        trust_contract = authorization["contract"]
        trust_gate = authorization["gate"]
    except PolicyDenied as exc:
        return {
            "success": False,
            "status": "blocked",
            "error": str(exc),
            "code": "trust_gate_denied",
            "policy": exc.decision,
        }
    # Ticket-triggered paths must reuse the ticket's durable Development
    # thread.  Older callers only supplied ticket_id, which allowed each
    # retry/spawn path to create a fresh ordinary Chat containing the brief.
    # Resolve the existing source link centrally before the identity gateway
    # runs, so every entry point has the same idempotent behavior.
    if chat_id is None and ticket_id is not None:
        with (_session_provider or get_session)() as db:
            ticket = db.get(KanbanTicket, int(ticket_id))
            if ticket is not None and ticket.source_chat_id is not None:
                chat_id = int(ticket.source_chat_id)
    if ticket_id is not None and chat_id is not None:
        from distr.core.workflow.development_threads import is_development_thread
        with (_session_provider or get_session)() as db:
            if not is_development_thread(db, int(chat_id)):
                chat_id = None
    try:
        if chat_id is not None:
            from distr.core.db import Chat

            with (_session_provider or get_session)() as db:
                chat = db.get(Chat, int(chat_id))
                if chat is None or chat.parent_id is not None:
                    raise ValueError(f"Development thread #{chat_id} was not found.")
                if group_scope is not None and chat.project_id != scope["project_id"]:
                    return {"status": "blocked", "error": "The linked Development thread belongs to a different project."}
                existing = development_thread_metadata(chat)
                if not queued and scope.get("project_id") is None and chat.project_id is not None:
                    scope["project_id"] = int(chat.project_id)
            if str(existing.get("board_provider") or "").strip().lower() not in {"", "local", "database", "decisions"}:
                for key in ("board_provider", "board_key", "board_ticket_key", "board_ticket_title", "board_ticket_lane"):
                    scope[key] = existing.get(key) or scope.get(key)
            try:
                mark_development_thread(
                    int(chat_id),
                    workflow_id=int(workflow_id),
                    ticket_id=int(ticket_id) if ticket_id is not None else existing.get("ticket_id"),
                    source_type=existing.get("source_type") or "prompt",
                    source_ref=existing.get("source_ref"),
                    board_key=scope["board_key"] or existing.get("board_key"),
                    board_provider=scope["board_provider"] or existing.get("board_provider"),
                    board_ticket_key=scope["board_ticket_key"] or existing.get("board_ticket_key"),
                    board_ticket_title=scope["board_ticket_title"] or existing.get("board_ticket_title"),
                    board_ticket_lane=scope["board_ticket_lane"] or existing.get("board_ticket_lane"),
                    _session_provider=_session_provider,
                    **({"expected_workflow_project": (int(workflow_id), project_id)} if save_prompt else {}),
                )
            except DevelopmentThreadConflict as exc:
                if save_prompt:
                    return {"status": "blocked", "error": str(exc)}
                raise
        else:
            chat_id = ensure_development_thread(
                workflow_id=int(workflow_id),
                title=scope["title"],
                project_id=scope["project_id"],
                ticket_id=int(ticket_id) if ticket_id is not None else None,
                starting_question=str(context or "").strip() or None,
                source_type=source_type,
                source_ref=source_ref,
                board_key=scope["board_key"],
                board_provider=scope["board_provider"],
                board_ticket_key=scope["board_ticket_key"],
                board_ticket_title=scope["board_ticket_title"],
                board_ticket_lane=scope["board_ticket_lane"],
                _session_provider=_session_provider,
            )
    except Exception as exc:
        raise DevelopmentThreadPreparationError(
            f"The Development thread could not be prepared before execution: {exc}"
        ) from exc
    identity_key = development_identity_key(
        chat_id=int(chat_id),
        source_type=source_type,
        source_ref=source_ref,
        ticket_id=int(ticket_id) if ticket_id is not None else None,
        board_provider=scope["board_provider"],
        board_key=scope["board_key"],
        board_ticket_key=scope["board_ticket_key"],
    )

    if ticket_id is not None:
        with (_session_provider or get_session)() as db:
            if group_scope is not None and db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            ticket = db.get(KanbanTicket, int(ticket_id), with_for_update=group_scope is not None)
            error = queue_scope_error(ticket) or watchdog_error(db)
            if error:
                return {"status": "blocked", "error": error}
            if ticket is None:
                raise ValueError(f"Ticket #{ticket_id} disappeared before execution.")
            from distr.core.workflow.development_threads import is_development_thread
            if ticket.source_chat_id is None or is_development_thread(db, ticket.source_chat_id):
                ticket.source_chat_id = int(chat_id)
            if not implicit_queue:
                ticket.linked_workflow_id = int(workflow_id)
                if group_scope is None and scope["project_id"] is not None:
                    ticket.linked_project_id = int(scope["project_id"])
            db.commit()
        from distr.core.incoming.media import sync_thread_files_safely
        sync_thread_files_safely(int(chat_id), int(ticket_id))

    metadata = dict(run_metadata or {})
    metadata["trust_contract"] = trust_contract
    metadata["trust_contract_id"] = str(trust_contract.get("id") or "")
    if save_prompt:
        metadata["expected_thread_project_id"] = project_id
    routing_assessment = (
        dict(metadata.get("routing_assessment") or {})
        if isinstance(metadata.get("routing_assessment"), dict)
        else {}
    )
    assessed_route = (
        dict(routing_assessment.get("route") or {})
        if isinstance(routing_assessment.get("route"), dict)
        else {}
    )
    if routing_assessment.get("complexity"):
        assessed_route.setdefault("complexity", str(routing_assessment["complexity"]))
    if assessed_route:
        current_route = (
            dict(metadata.get("execution_route") or {})
            if isinstance(metadata.get("execution_route"), dict)
            else {}
        )
        metadata["execution_route"] = {**assessed_route, **current_route}
    # fix2: an explicit thread composer route (manual) is the higher-level
    # selection. It beats inherited relaunch routes, complexity routes and
    # every workflow step pin; steps inherit it via run_data["thread_route"].
    try:
        from distr.core.workflow.development_threads import thread_execution_route

        thread_route = thread_execution_route(int(chat_id), _session_provider=_session_provider)
    except Exception:
        thread_route = {}
    if thread_route:
        previous_route = (
            dict(metadata.get("execution_route") or {})
            if isinstance(metadata.get("execution_route"), dict)
            else {}
        )
        merged_route = dict(thread_route)
        complexity = previous_route.get("complexity") or routing_assessment.get("complexity")
        if complexity:
            merged_route["complexity"] = str(complexity)
        for key in ("fallback_backend", "fallback_model", "fallback_model_provider"):
            if previous_route.get(key) and not str(previous_route.get(key)).endswith(":free"):
                merged_route[key] = previous_route[key]
        if previous_route and (
            previous_route.get("backend"), previous_route.get("model")
        ) != (merged_route.get("backend"), merged_route.get("model")):
            merged_route["replaced_route"] = {
                key: previous_route.get(key)
                for key in ("backend", "model", "model_provider", "source")
            }
        metadata["execution_route"] = merged_route
        metadata["thread_route"] = dict(thread_route)
        metadata.pop("step_routes", None)
    metadata.update({
        "chat_id": int(chat_id),
        "studio": True,
        "work_item_identity": identity_key,
        "source_type": str(source_type or metadata.get("source_type") or "web"),
        "source_ref": source_ref,
        "project_id": scope["project_id"],
        "board_key": scope["board_key"],
        "board_provider": scope["board_provider"],
        "board_ticket_key": scope["board_ticket_key"],
        "orchestration": {
            "owner_type": "development_thread",
            "owner_chat_id": int(chat_id),
            "agent_role": "workflow_orchestrator",
            "execution_kind": "deterministic_orchestrator_subagent",
            "workflow_id": int(workflow_id),
            "specialist_workers_are_children": True,
            "report_to_parent_thread": True,
        },
    })
    metadata = {key: value for key, value in metadata.items() if value not in (None, "")}

    from distr.core.workflow.service import start_workflow_run

    result = start_workflow_run(
        int(workflow_id),
        context=str(context or "").strip() or None,
        start_step_id=start_step_id,
        board_id=scope["board_id"],
        ticket_id=int(ticket_id) if ticket_id is not None else None,
        run_metadata=metadata,
        event_queue=event_queue,
        dispatch_async=dispatch_async,
        **({"save_prompt": True} if save_prompt else {}),
        **({"_inbox_launch_ref": _inbox_launch_ref} if _inbox_launch_ref else {}),
    )
    if not isinstance(result, dict):
        result = {"status": "running"}
    result["chat_id"] = int(chat_id)
    result["development_url"] = f"/development/threads/{int(chat_id)}/"
    result["work_item_identity"] = identity_key
    return result

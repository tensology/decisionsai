"""Workflow ticket group queueing, handoff scope checks, and auto-advance."""
import json
import os
import threading
from typing import Any, Dict, List, Optional
from uuid import uuid4

from distr.core.db.workflow import (
    AutoWorkflow, AutoWorkflowStep, AutoWorkflowRun,
    AutoWorkflowStepResult,
)
from distr.core.kanban.lifecycle import DELIVERY_DONE_LANE
from distr.core.workflow.dispatcher._runtime import disp_mod as _d

def _ticket_group_common_metadata(metadata) -> dict:
    """Keep ticket identity and routing out of metadata shared by the group."""
    if not isinstance(metadata, dict):
        return {}
    ticket_fields = {
        "chat_id", "development_turn_id", "workflow_id",
        "project_id", "project_name", "project_folder", "project_description",
        "board_id", "board_name", "board_source", "board_key", "board_provider",
        "board_ticket_key", "ticket_id", "ticket_title", "lane_name", "priority",
        "ticket_workflow_brief", "execution_route", "thread_route", "step_routes",
    }
    return {key: value for key, value in metadata.items() if key not in ticket_fields}


def _queue_already_advanced(db, workflow_id: int, predecessor_id: int) -> bool:
    from sqlalchemy import case, func

    data = case((func.json_valid(AutoWorkflowRun.run_data) == 1, AutoWorkflowRun.run_data), else_="{}")
    return any(db.query(AutoWorkflowRun).with_entities(AutoWorkflowRun.id).filter(
        AutoWorkflowRun.workflow_id == workflow_id,
        AutoWorkflowRun.id > predecessor_id,
        func.json_extract(data, "$.auto_queued_from_run_id") == predecessor_id,
    ).limit(1))


def _ticket_queue_handoff_scope(ticket):
    lane = ticket.lane if ticket is not None else None
    if lane is None or lane.board is None:
        return None
    return {
        "ticket_id": ticket.id,
        "board_id": lane.board_id,
        "project_id": ticket.linked_project_id or lane.board.default_project_id,
        "linked_workflow_id": ticket.linked_workflow_id,
        "queue_position": int(ticket.workflow_queue_position or 0),
    }


def _queue_handoff_matches(ticket, data):
    scope = data.get("queue_handoff_pending")
    return (isinstance(scope, dict) and scope == _d()._ticket_queue_handoff_scope(ticket)
            and ticket.workflow_status == "completed")


def _complete_ticket_queue_handoff(run_id: int, workflow_id: int) -> None:
    # The successor is deduplicated under the admission writer transaction.
    # Keep the marker until the handoff returns so a crash can retry it.
    if _d()._maybe_auto_start_next_queued_ticket(run_id, workflow_id) is False:
        return
    with _d().get_session() as db:
        run = _d().lock_step_result_run(db, run_id)
        if run is None or run.workflow_id != workflow_id or run.status != "completed":
            return
        try:
            data = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            return
        if isinstance(data, dict) and "queue_handoff_pending" in data:
            data.pop("queue_handoff_pending")
            data["queue_handoff_finished"] = True
            run.run_data = json.dumps(data)
            db.commit()


def _queued_run_scope_error(db, run, metadata, *, lock_ticket=False):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.workflow.ticket_dispatch import implicit_queue_ticket_error, ticket_group_scope_error

    if not isinstance(metadata, dict) or metadata.get("source_type") != "workflow_queue":
        return "The saved queue scope is unavailable."
    ticket = db.get(KanbanTicket, run.ticket_id, with_for_update=lock_ticket,
                    populate_existing=lock_ticket) if run.ticket_id is not None else None
    scope = metadata.get("ticket_group_scope")
    if isinstance(scope, dict):
        return ticket_group_scope_error(ticket, run.workflow_id, scope, automatic=True)
    return implicit_queue_ticket_error(ticket, run.workflow_id, run.board_id, metadata.get("project_id"))


def _stop_queued_run_if_scope_changed(
    db, run, metadata, *, claimed_step_id=None, accepting_result=False, running_worker=False,
):
    reason = _d()._queued_run_scope_error(db, run, metadata, lock_ticket=True)
    if not reason:
        return None
    if not isinstance(metadata, dict) or metadata.get("source_type") != "workflow_queue":
        metadata = {"source_type": "workflow_queue"}
    if running_worker:
        warning = f"The queued run stopped while its worker was active. {reason}"
    elif accepting_result:
        warning = f"The queued worker result was withheld. {reason}"
    else:
        warning = f"The queued run stopped before dispatching its next step. {reason}"
    metadata.update(queue_scope_changed=True, terminal_warning=warning)
    metadata.pop("early_ide_completion", None)
    metadata.pop("queue_terminal_pending", None)
    run.run_data = json.dumps(metadata)
    run.status = "failed"
    run.completed_at = _d().utc_now_naive()
    run_id = run.id
    if claimed_step_id is not None:
        # The same step definition can be active in another run.
        step = db.get(AutoWorkflowStep, claimed_step_id, with_for_update=True)
        other_run = db.query(AutoWorkflowRun.id).filter(
            AutoWorkflowRun.id != run_id,
            AutoWorkflowRun.current_step_id == claimed_step_id,
            AutoWorkflowRun.status.in_(("running", "waiting")),
        ).first()
        if step and step.status == "running" and other_run is None:
            step.status = "failed" if accepting_result or running_worker else "pending"
    db.commit()
    _d()._cleanup_run(run_id)
    _d().increment_workflow_updated()
    return {"status": "failed", "error": warning}


def _recheck_queued_run_scope(
    run_id: int, *, claimed_step_id: int | None = None, accepting_result: bool = False,
    running_worker: bool = False,
) -> dict | None:
    with _d().get_session() as db:
        if running_worker:
            current = db.get(AutoWorkflowRun, run_id)
            if (current is not None and current.current_step_id == claimed_step_id
                    and _d().accepts_step_result(current, claimed_step_id)):
                try:
                    metadata = json.loads(current.run_data or "{}")
                except (TypeError, ValueError):
                    metadata = None
                if not _d()._queued_run_scope_error(db, current, metadata):
                    return None
        run = _d().lock_step_result_run(db, run_id)
        if run is None or run.status not in {"running", "waiting"}:
            return {"success": False, "status": run.status if run else "missing", "ignored": True}
        if claimed_step_id is not None and run.current_step_id != claimed_step_id:
            return {"success": False, "status": run.status, "ignored": True}
        try:
            metadata = json.loads(run.run_data or "{}")
        except (TypeError, ValueError):
            metadata = None
        return _d()._stop_queued_run_if_scope_changed(
            db, run, metadata, claimed_step_id=claimed_step_id, accepting_result=accepting_result,
            running_worker=running_worker,
        )


def _record_ticket_queue_hold(
    workflow_id: int, run_id: int, ticket_id: int, reason: str, *, board_id=None, project_id=None,
) -> None:
    _d().logger.info("Queue auto-advance held for workflow %s after run %s: ticket %s (%s)",
                workflow_id, run_id, ticket_id, reason)
    try:
        from distr.core.initiative.outcome_flow import audit

        scope = {"workflow_id": workflow_id, "run_id": run_id, "ticket_id": ticket_id}
        if board_id is not None:
            scope["board_id"] = int(board_id)
        if project_id is not None:
            scope["project_id"] = int(project_id)
        audit("workflow_queue_held", orchestrator_scope=scope, previous_run_id=run_id,
              reason=reason, summary=reason, status="held")
    except Exception:
        _d().logger.debug("Could not record queue hold for run %s", run_id, exc_info=True)


def _maybe_auto_start_next_queued_ticket(run_id: int, workflow_id: int) -> bool | None:
    """Advance a ticket chain after its previous ticket completes successfully."""
    from sqlalchemy import and_, func, or_
    from distr.core.workflow.ticket_dispatch import IMPLICIT_QUEUE_TERMINAL, compact_ticket_run_ref, hydrate_ticket_run_ref

    try:
        with _d().get_session() as db:
            run_rec = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == run_id).first()
            wf = db.query(AutoWorkflow).filter(AutoWorkflow.id == workflow_id).first()
            if not run_rec or run_rec.status != "completed" or not wf or not run_rec.ticket_id:
                return
            run_settings = _d()._workflow_run_settings(wf)
            if _d()._queue_already_advanced(db, workflow_id, run_id):
                return
            from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

            current_ticket = db.query(KanbanTicket).filter(
                KanbanTicket.id == int(run_rec.ticket_id)
            ).first()
            if not current_ticket:
                return
            try:
                run_data = json.loads(run_rec.run_data or "{}")
            except Exception:
                run_data = {}
            if (not isinstance(run_data, dict) or run_data.get("skip_ticket_queue_advance") is True
                    or run_data.get("queue_handoff_finished") is True):
                return
            if "queue_handoff_pending" in run_data and not _d()._queue_handoff_matches(current_ticket, run_data):
                _d().logger.info("Queue handoff from run %s stopped because its completed ticket changed", run_id)
                return
            group_items = (
                run_data.get("ticket_group_items")
                if isinstance(run_data.get("ticket_group_items"), list)
                else []
            )
            if run_settings.get("execution_mode") != "sequential" and not group_items:
                return
            group_index = int(run_data.get("ticket_group_index") or 0)
            if group_items and group_index + 1 >= len(group_items):
                return
            if group_items and group_index + 1 < len(group_items):
                next_item = group_items[group_index + 1]
                if not isinstance(next_item, dict) or next_item.get("ticket_id") is None:
                    return
                try:
                    hydrated = hydrate_ticket_run_ref(next_item, workflow_id, automatic=True)
                except ValueError as exc:
                    _d()._record_ticket_queue_hold(workflow_id, run_id, int(next_item["ticket_id"]), str(exc),
                                              board_id=next_item.get("board_id"), project_id=next_item.get("project_id"))
                    return
                next_ticket_id = int(hydrated["ticket_id"])
                board_id = hydrated.get("board_id")
                run_metadata = dict(hydrated.get("run_metadata") or {})
                common_metadata = _d()._ticket_group_common_metadata(run_data.get("ticket_group_common_metadata"))
                run_metadata.update(common_metadata)
                run_metadata.update({
                    "ticket_group_id": run_data.get("ticket_group_id"),
                    "ticket_group_scope": compact_ticket_run_ref(next_item),
                    "ticket_group_index": group_index + 1,
                    "ticket_group_size": len(group_items),
                    "ticket_group_items": group_items,
                    "ticket_group_common_metadata": common_metadata,
                    "auto_queued_from_run_id": run_id,
                })
                group_context = str(hydrated.get("context") or "").strip() or None
                next_group_item = {
                    "ticket_id": next_ticket_id,
                    "board_id": int(board_id) if board_id is not None else None,
                    "context": group_context,
                    "run_metadata": run_metadata,
                }
            else:
                next_group_item = None
            current_pos = int(current_ticket.workflow_queue_position or 0)
            queue_board_id = run_rec.board_id or getattr(getattr(current_ticket, "lane", None), "board_id", None)
            next_ticket = None
            if next_group_item is None:
                if queue_board_id is None:
                    return
                from distr.core.initiative.attention import recorded_ticket_hold_reason

                position = func.coalesce(KanbanTicket.workflow_queue_position, 0)
                candidates = (
                    db.query(KanbanTicket)
                    .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                    .join(KanbanBoard, KanbanLane.board_id == KanbanBoard.id)
                    .filter(
                        KanbanTicket.linked_workflow_id == workflow_id,
                        KanbanTicket.merged_into_ticket_id.is_(None),
                        or_(position > current_pos,
                            and_(position == current_pos, KanbanTicket.id > run_rec.ticket_id)),
                        KanbanLane.board_id == int(queue_board_id),
                        func.lower(func.trim(KanbanLane.name)) != DELIVERY_DONE_LANE.lower(),
                        func.lower(func.trim(func.coalesce(KanbanTicket.workflow_status, ""))).notin_(
                            IMPLICIT_QUEUE_TERMINAL
                        ),
                    )
                    .order_by(position.asc(), KanbanTicket.id.asc())
                    .with_entities(
                        KanbanTicket.id,
                        func.coalesce(KanbanTicket.linked_project_id, KanbanBoard.default_project_id).label("project_id"),
                        KanbanTicket.context_notes,
                    )
                )
                next_ticket = next(
                    (row for row in candidates if not recorded_ticket_hold_reason(row.context_notes)), None,
                )
            if next_group_item is None and not next_ticket:
                return
            if next_group_item is not None:
                next_ticket_id = next_group_item["ticket_id"]
                board_id = next_group_item["board_id"]
                group_context = next_group_item["context"]
                run_metadata = next_group_item["run_metadata"]
            else:
                next_ticket_id = int(next_ticket.id)
                board_id = int(queue_board_id)
                selected_project_id = next_ticket.project_id

        if next_group_item is None:
            audit_scope = {"board_id": board_id, "project_id": selected_project_id}
            try:
                hydrated = hydrate_ticket_run_ref({
                    "ticket_id": next_ticket_id, "board_id": board_id, "project_id": selected_project_id,
                }, workflow_id)
            except ValueError as exc:
                _d()._record_ticket_queue_hold(workflow_id, run_id, next_ticket_id, str(exc), **audit_scope)
                return
            if hydrated.get("board_id") != board_id:
                _d()._record_ticket_queue_hold(workflow_id, run_id, next_ticket_id,
                                          "The queued ticket is no longer on its selected board.", **audit_scope)
                return
            group_context = hydrated.get("context") or None
            run_metadata = {**(hydrated.get("run_metadata") or {}), "auto_queued_from_run_id": run_id}
            if str(run_metadata.get("project_id") or "") != str(selected_project_id or ""):
                _d()._record_ticket_queue_hold(workflow_id, run_id, next_ticket_id,
                                          "The queued ticket is no longer assigned to its selected project.", **audit_scope)
                return
        else:
            group_scope = run_metadata["ticket_group_scope"]
            audit_scope = {"board_id": group_scope.get("board_id", board_id),
                           "project_id": group_scope.get("project_id", run_metadata.get("project_id"))}

        try:
            # Initiative: the queue doesn't start set-aside work on its own (ignored project or client).
            from distr.core.initiative.attention import ticket_hold_reason

            held = ticket_hold_reason(int(next_ticket_id))
        except Exception:
            held = ""
        if held:
            _d()._record_ticket_queue_hold(workflow_id, run_id, next_ticket_id, held, **audit_scope)
            return

        from distr.core.workflow.work_dispatch import dispatch_work_item

        result = dispatch_work_item(
            workflow_id=int(workflow_id),
            context=group_context,
            board_id=board_id,
            ticket_id=int(next_ticket_id),
            source_type="workflow_queue",
            source_ref=f"run:{int(run_id)}:next:{int(next_ticket_id)}",
            run_metadata=run_metadata or None,
            dispatch_async=True,
            _session_provider=_d().get_session,
        )
        if result.get("error"):
            if result.get("status") == "blocked":
                _d()._record_ticket_queue_hold(workflow_id, run_id, next_ticket_id, str(result["error"]), **audit_scope)
                return
            _d().logger.info(
                "Queue auto-advance skipped for workflow %s after run %s: %s",
                workflow_id,
                run_id,
                result.get("error"),
            )
            return None if result.get("status") == "already_dispatched" else False
        try:
            from distr.gui.web.kanban_events import increment_kanban_updated

            _d().increment_kanban_updated(
                board_id=board_id,
                event_type="queue_auto_advance",
                payload={
                    "workflow_id": workflow_id,
                    "previous_run_id": run_id,
                    "next_run_id": result.get("run_id"),
                    "next_ticket_id": next_ticket_id,
                },
            )
        except Exception:
            _d().logger.debug("Could not emit queue_auto_advance kanban event", exc_info=True)
    except Exception:
        _d().logger.debug("Queue auto-advance failed for run %s", run_id, exc_info=True)
        return False


def start_workflow_ticket_group(
    workflow_id: int,
    ticket_items: List[Dict[str, Any]],
    *,
    run_metadata: Optional[Dict[str, Any]] = None,
    dispatch_async: bool = True,
) -> Dict[str, Any]:
    """Start an explicit group of ticket runs using the workflow queue policy."""
    normalized: List[Dict[str, Any]] = []
    seen: set[int] = set()
    for raw in ticket_items or []:
        if not isinstance(raw, dict) or raw.get("ticket_id") is None:
            continue
        ticket_id = int(raw["ticket_id"])
        if ticket_id in seen:
            continue
        seen.add(ticket_id)
        normalized.append({
            "ticket_id": ticket_id,
            "board_id": int(raw["board_id"]) if raw.get("board_id") is not None else None,
        })
    if not normalized:
        return {"error": "No valid tickets were supplied"}

    from distr.core.workflow.ticket_dispatch import hydrate_ticket_run_ref, snapshot_ticket_group_ref

    group_refs: List[tuple[int, Dict[str, Any]]] = []
    errors: List[Dict[str, Any]] = []
    ticket_results: List[Dict[str, Any]] = []
    with _d().get_session() as db:
        workflow = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
        if not workflow:
            return {"error": "Workflow not found"}
        from distr.core.workflow.step_validator import workflow_start_error
        error = workflow_start_error(workflow)
        if error:
            return {"error": error}
        settings = _d()._workflow_run_settings(workflow)
        mode = settings["execution_mode"]
        from distr.core.db.kanban import KanbanTicket
        from distr.core.work_intake.service import record_ui_ticket_request, ticket_request_source

        recorded_requests = False
        for index, item in enumerate(normalized):
            try:
                ref = snapshot_ticket_group_ref(db, item, int(workflow_id))
                ticket_row = db.get(KanbanTicket, int(ref["ticket_id"]))
                if ticket_row is not None and not ticket_request_source(ticket_row):
                    record_ui_ticket_request(ticket_row, f"/workflows/{int(workflow_id)}/run-ticket-group")
                    recorded_requests = True
                group_refs.append((index, ref))
            except ValueError as exc:
                if mode == "sequential":
                    return {"error": str(exc)}
                errors.append({"ticket_id": item["ticket_id"], "error": str(exc)})
                ticket_results.append({
                    "ticket_id": item["ticket_id"],
                    "status": "declined",
                    "run_id": None,
                    "chat_id": None,
                    "reason": str(exc),
                })
        if recorded_requests:
            db.commit()

    group_id = uuid4().hex
    if mode == "parallel":
        from distr.core.kanban.project_watchdog import MAX_ACTIVE_TICKETS

        board_groups: dict[int, list[tuple[int, dict]]] = {}
        for item in group_refs:
            board_groups.setdefault(item[1]["board_id"], []).append(item)
        width = max(1, min(MAX_ACTIVE_TICKETS, int(settings["max_parallel_tickets"] or 1)))
        chains = [items[offset::width] for items in board_groups.values()
                  for offset in range(min(width, len(items)))]
    else:
        chains = [group_refs] if group_refs else []
    started: List[Dict[str, Any]] = []
    queued_count = 0
    common_metadata = _d()._ticket_group_common_metadata(run_metadata)
    for chain in chains:
        _, ref = chain[0]
        try:
            item = hydrate_ticket_run_ref(ref, int(workflow_id))
        except ValueError as exc:
            errors.append({"ticket_id": ref["ticket_id"], "error": str(exc)})
            ticket_results.append({
                "ticket_id": ref["ticket_id"],
                "status": "declined",
                "run_id": None,
                "chat_id": None,
                "reason": str(exc),
            })
            continue
        metadata = dict(item["run_metadata"])
        metadata.update(common_metadata)
        metadata.update({
            "ticket_group_id": group_id,
            "ticket_group_scope": ref,
            "ticket_group_index": 0,
            "ticket_group_size": len(chain),
            "ticket_group_items": [item for _, item in chain],
            "ticket_group_common_metadata": common_metadata,
        })
        from distr.core.workflow.work_dispatch import dispatch_work_item

        result = dispatch_work_item(
            workflow_id=int(workflow_id),
            context=item["context"] or None,
            board_id=item["board_id"],
            ticket_id=item["ticket_id"],
            source_type="ticket_group",
            source_ref=f"group:{group_id}:ticket:{int(item['ticket_id'])}",
            run_metadata=metadata,
            dispatch_async=dispatch_async,
            _session_provider=_d().get_session,
        )
        if result.get("error"):
            reason_text = str(result["error"])
            errors.append({"ticket_id": item["ticket_id"], "error": reason_text})
            ticket_results.append({
                "ticket_id": item["ticket_id"],
                "status": "declined",
                "run_id": None,
                "chat_id": None,
                "reason": reason_text,
            })
        elif result.get("run_id") is None:
            reason_text = str(result.get("message") or result.get("status") or "Run could not be started")
            errors.append({
                "ticket_id": item["ticket_id"],
                "error": reason_text,
            })
            ticket_results.append({
                "ticket_id": item["ticket_id"],
                "status": "declined",
                "run_id": None,
                "chat_id": None,
                "reason": reason_text,
            })
        else:
            started.append({
                "ticket_id": item["ticket_id"],
                "run_id": result.get("run_id"),
                "chat_id": result.get("chat_id"),
            })
            ticket_results.append({
                "ticket_id": item["ticket_id"],
                "status": "started",
                "run_id": result.get("run_id"),
                "chat_id": result.get("chat_id"),
                "reason": "launched",
            })
            for _, queued_ref in chain[1:]:
                ticket_results.append({
                    "ticket_id": queued_ref["ticket_id"],
                    "status": "queued",
                    "run_id": None,
                    "chat_id": None,
                    "reason": f"queued_behind_ticket_{item['ticket_id']}",
                })
            queued_count += len(chain) - 1

    return {
        "success": bool(started),
        "group_id": group_id,
        "mode": mode,
        "ticket_count": len(normalized),
        "started": started,
        "errors": errors,
        "ticket_results": ticket_results,
        "queued_count": queued_count,
    }


def append_workflow_ticket_group(
    run_id: int,
    ticket_items: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Append explicitly selected tickets to a live sequential group.

    This is intentionally explicit: a second Run All request never silently joins
    unrelated work, while an orchestrator can repair an undersized handoff without
    cancelling the active ticket or losing its progress.
    """
    normalized: List[Dict[str, Any]] = []
    seen: set[int] = set()
    for raw in ticket_items or []:
        if not isinstance(raw, dict) or raw.get("ticket_id") is None:
            continue
        ticket_id = int(raw["ticket_id"])
        if ticket_id in seen:
            continue
        seen.add(ticket_id)
        normalized.append({
            "ticket_id": ticket_id,
            "board_id": int(raw["board_id"]) if raw.get("board_id") is not None else None,
            "context": str(raw.get("context") or ""),
            "run_metadata": dict(raw.get("run_metadata") or {}),
        })
    if not normalized:
        return {"error": "No valid tickets were supplied"}

    with _d().get_session() as db:
        run = db.query(AutoWorkflowRun).filter(AutoWorkflowRun.id == int(run_id)).first()
        if not run:
            return {"error": "Workflow run not found"}
        if run.status not in {"running", "waiting"}:
            return {"error": f"Workflow run is not active (status: {run.status})"}
        workflow = db.query(AutoWorkflow).filter(AutoWorkflow.id == int(run.workflow_id)).first()
        if not workflow or _d()._workflow_run_settings(workflow).get("execution_mode") != "sequential":
            return {"error": "Tickets can only be appended to an active sequential workflow group"}
        try:
            run_data = json.loads(run.run_data or "{}") or {}
        except Exception:
            run_data = {}
        group_items = run_data.get("ticket_group_items")
        group_items = list(group_items) if isinstance(group_items, list) else []
        existing_ids = {
            int(item["ticket_id"])
            for item in group_items
            if isinstance(item, dict) and item.get("ticket_id") is not None
        }
        if run.ticket_id and int(run.ticket_id) not in existing_ids:
            group_items.insert(0, {
                "ticket_id": int(run.ticket_id),
                "board_id": int(run.board_id) if run.board_id is not None else None,
            })
            existing_ids.add(int(run.ticket_id))
        from distr.core.workflow.ticket_dispatch import compact_ticket_run_ref, snapshot_ticket_group_ref

        group_items = [compact_ticket_run_ref(item) for item in group_items if isinstance(item, dict) and item.get("ticket_id") is not None]
        try:
            appended = [snapshot_ticket_group_ref(db, item, int(run.workflow_id))
                        for item in normalized if item["ticket_id"] not in existing_ids]
        except ValueError as exc:
            return {"error": str(exc)}
        group_items.extend(appended)
        run_data["ticket_group_id"] = run_data.get("ticket_group_id") or uuid4().hex
        run_data["ticket_group_items"] = group_items
        run_data["ticket_group_size"] = len(group_items)
        run.run_data = json.dumps(run_data, default=str)
        group_index = int(run_data.get("ticket_group_index") or 0)
        result = {
            "success": True,
            "run_id": int(run.id),
            "group_id": run_data["ticket_group_id"],
            "ticket_count": len(group_items),
            "appended_ticket_ids": [item["ticket_id"] for item in appended],
            "queued_count": max(0, len(group_items) - group_index - 1),
        }
    return result


def _clear_workflow_env() -> None:
    """Clear workflow run context environment variables and thread-local entry."""
    os.environ.pop("DECISIONS_WORKFLOW_RUN_ID", None)
    os.environ.pop("DECISIONS_WORKFLOW_STEP_ID", None)
    os.environ.pop("DECISIONS_WORKFLOW_ID", None)
    _d()._clear_workflow_thread_env(threading.get_ident())

"""Ticket CRUD, workflow queue, validation, audit, time, files, links, and todos routes."""
from fastapi import APIRouter, HTTPException, File, UploadFile, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload
from typing import Optional, List, Tuple, Any
from urllib.parse import quote, urlparse, unquote
from datetime import datetime, timezone
import html
import json
import logging
import mimetypes
import re
import os
import shutil
import subprocess
import tempfile
import threading
import asyncio
import secrets
import time
import base64
from pathlib import Path
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives import serialization

from distr.core.paths import DB_DIR
from distr.gui.web.pagination import clamp_limit, clamp_offset
from distr.core.integrations.telegram.utils import relay_internal_token
from distr.core.integrations.whatsapp.paths import resolve_whatsapp_media_disk_path
from distr.core.kanban.ticket_policy import (
    infer_ticket_complexity,
    normalize_source_provider,
    normalize_ticket_complexity,
    resolve_ticket_complexity,
)
from distr.core.kanban.lifecycle import ensure_delivery_lanes, ensure_project_boards
from distr.core.kanban.validation import (
    ValidationBlocked, inspect_ticket_validation, record_ticket_acceptance, require_validation_lane,
)
from distr.core.db.orm_compat import orm_get_by_id
from distr.core.db import WhatsAppMessage
from distr.core.db.kanban import (
    KanbanBoard, KanbanLane, KanbanTicket,
    KanbanTicketFile, KanbanTicketLink, KanbanTicketTodo, KanbanTicketAuditEntry,
)
from distr.core.db.projects import Project
from distr.gui.web.routes.kanban._runtime import (
    KANBAN_UPLOADS_DIR,
    get_session,
    logger,
    ticket_file_payload as _ticket_file_payload,
)
from distr.gui.web.routes.kanban.schemas import (
    LinkCreate,
    TicketCreate,
    TicketMove,
    TicketTimeSpentAddRequest,
    TicketUpdate,
    TodoCreate,
    TodoUpdate,
    WorkflowTicketReorder,
)
from distr.gui.web.routes.kanban.external_sync import (
    _apply_ticket_source_fields,
    _emit_ticket_channel_intake,
    _is_valid_time_tracking_value,
    _project_context_payload,
    _sync_local_ticket_to_external,
    _ticket_source_payload,
)
from distr.gui.web.routes.kanban.external_board_cache import (
    _find_existing_external_copy,
)
from distr.gui.web.routes.kanban.whatsapp_intake import (
    _whatsapp_snapshot_group_filter,
)
from distr.gui.web.routes.kanban.dispatch_routes import (
    _resolve_ticket_execution_route,
)


def register_ticket_routes(router: APIRouter) -> None:
    @router.post("/tickets/tickets")
    async def create_ticket(payload: TicketCreate, request: Request = None):
        from distr.core.kanban.lane_history import request_is_browser_ui
        human_ui = request_is_browser_ui(request)
        source = {}
        if not human_ui:
            from distr.core.work_intake.service import current_request_source, request_precondition_error
            source = current_request_source(payload.source_chat_id) if payload.source_chat_id else {}
            error = request_precondition_error(source.get("source_request_quote"), source.get("source_turn_id"))
            if error:
                raise HTTPException(409, error)
        with get_session() as s:
            lane = orm_get_by_id(s, KanbanLane,payload.lane_id)
            if not lane:
                raise HTTPException(404, "Lane not found")
            # Get board defaults for new tickets
            board = orm_get_by_id(s, KanbanBoard,lane.board_id)
            max_pos = max([t.position for t in lane.tickets], default=-1)
            complexity = resolve_ticket_complexity(
                payload.title,
                payload.description or "",
                requested=payload.complexity,
            )
            from distr.core.project_routing import infer_ticket_project
            routing = infer_ticket_project(s, f"{payload.title}\n{payload.description or ''}",
                source_chat_id=payload.source_chat_id,
                current_project_id=board.default_project_id if board else None)
            ticket = KanbanTicket(
                lane_id=payload.lane_id, title=payload.title,
                description=payload.description or "", priority=payload.priority or "medium",
                complexity=complexity,
                position=max_pos + 1,
                linked_workflow_id=None,
                linked_project_id=routing["project_id"],
                linked_snippet_id=board.default_snippet_id if board else None,
                linked_action_id=board.default_action_id if board else None,
                source_chat_id=payload.source_chat_id,
            )
            _apply_ticket_source_fields(ticket, payload)
            from distr.core.work_intake.service import record_ticket_request, record_ui_ticket_request
            if human_ui:
                record_ui_ticket_request(ticket, "/tickets/tickets")
            else:
                record_ticket_request(ticket, source["source_request_quote"], source["source_turn_id"])
            s.add(ticket)
            s.flush()
            try:
                from distr.core.kanban.lane_history import record_lane_change

                record_lane_change(
                    s, int(ticket.id),
                    from_lane=None, to_lane=lane.name,
                    actor="system", reason="created", source="http_create",
                )
            except Exception:
                pass
            if ticket.source_chat_id:
                from distr.core.workflow.development_threads import synchronize_linked_ticket_title

                synchronize_linked_ticket_title(s, ticket)
            _emit_ticket_channel_intake(ticket, board=board)
            try:
                from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                hook_ensure_workspace("tickets", ticket.id, reason="create_ticket")
            except Exception:
                pass
            return JSONResponse({"success": True, "id": ticket.id, "lane_id": ticket.lane_id, "project_routing": routing})

    @router.get("/tickets/boards/{board_id}/tickets/{ticket_id}/development-thread")
    async def get_ticket_development_thread(board_id: int, ticket_id: int, expected_chat_id: int | None = None):
        from distr.core.db import Chat
        from distr.core.db.workflow import DevelopmentWorkItem
        from distr.core.workflow.development_sidebar import board_key_for
        from distr.core.workflow.development_threads import development_board, development_thread_metadata

        with get_session() as s:
            ticket = s.get(KanbanTicket, ticket_id)
            board = development_board(s, ticket_id=ticket_id) if ticket else None
            if not board or board.archived or board.id != board_id:
                raise HTTPException(404, "This ticket is no longer on the selected board.")
            chat_id = ticket.source_chat_id
            if expected_chat_id is not None and chat_id != expected_chat_id:
                raise HTTPException(409, "The ticket's thread link changed. Refresh the board and reopen the ticket.")
            owners = s.query(DevelopmentWorkItem.chat_id).filter_by(local_ticket_id=ticket_id).all()
            if any(owner_id != chat_id for (owner_id,) in owners):
                raise HTTPException(409, "The ticket has conflicting Development thread links.")
            if chat_id is None:
                return {"chat_id": None}
            project_id = ticket.linked_project_id if ticket.linked_project_id is not None else board.default_project_id
            project = s.get(Project, project_id) if project_id is not None else None
            root = s.get(Chat, chat_id)
            if not project or project.deleted_at is not None or not root or root.parent_id is not None or root.project_id != project_id:
                raise HTTPException(409, "The linked Development thread is outside the ticket's current project.")
            item = s.query(DevelopmentWorkItem).filter_by(chat_id=chat_id).first()
            if item:
                owner_matches = item.local_ticket_id == ticket_id and item.project_id == project_id
                thread_board = item.board_key
            else:
                metadata = development_thread_metadata(root)
                owner_matches = metadata.get("ticket_id") == ticket_id
                thread_board = metadata.get("board_key")
            # Imported tickets can retain the local board key from when their thread was linked.
            board_keys = (None, "", board_key_for(board), f"decisions:{board.id}")
            if not owner_matches or thread_board not in board_keys:
                raise HTTPException(409, "The linked Development thread belongs to a different board or ticket.")
            return {"chat_id": chat_id}

    @router.get("/tickets/tickets/{ticket_id}")
    async def get_ticket(ticket_id: int):
        from distr.core.planning.build import ticket_plan_sources

        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            lane = orm_get_by_id(s, KanbanLane, t.lane_id) if t.lane_id else None
            board = orm_get_by_id(s, KanbanBoard, lane.board_id) if lane else None
            linked_project = orm_get_by_id(s, Project, t.linked_project_id) if t.linked_project_id else None
            board_project = orm_get_by_id(s, Project, board.default_project_id) if board and board.default_project_id else None
            audit_entries = (
                s.query(KanbanTicketAuditEntry)
                .filter(KanbanTicketAuditEntry.ticket_id == t.id)
                .order_by(KanbanTicketAuditEntry.created_date.desc())
                .limit(50)
                .all()
            )
            return JSONResponse({
                "id": t.id, "lane_id": t.lane_id, "title": t.title,
                "description": t.description or "", "priority": t.priority or "medium",
                "complexity": normalize_ticket_complexity(t.complexity),
                "position": t.position,
                "time_estimate": t.time_estimate or "",
                "time_spent": t.time_spent or "",
                "external_source": t.external_source, "external_id": t.external_id,
                "external_url": t.external_url,
                "linked_workflow_id": t.linked_workflow_id,
                "workflow_queue_position": t.workflow_queue_position or 0,
                "linked_project_id": t.linked_project_id,
                **_project_context_payload(linked_project, "linked"),
                "board_id": board.id if board else None,
                "board_name": board.name if board else None,
                "board_default_project_id": board.default_project_id if board else None,
                **_project_context_payload(board_project, "board_default"),
                "plan_sources": ticket_plan_sources(s, t, board),
                "workflow_status": t.workflow_status,
                "linked_snippet_id": t.linked_snippet_id,
                "linked_action_id": t.linked_action_id,
                "whatsapp_message_id": t.whatsapp_message_id,
                "whatsapp_message_wa_id": t.whatsapp_message_wa_id,
                **_ticket_source_payload(t),
                "files": [_ticket_file_payload(t.id, f) for f in t.files],
                "links": [{"id": l.id, "title": l.title, "url": l.url} for l in t.links],
                "todos": [{"id": td.id, "text": td.text, "done": td.done, "position": td.position} for td in t.todos],
                "audit_entries": [
                    {
                        "id": entry.id,
                        "run_id": entry.run_id,
                        "step_id": entry.step_id,
                        "step_result_id": entry.step_result_id,
                        "execution_lane": entry.execution_lane,
                        "status": entry.status,
                        "final_verdict": entry.final_verdict,
                        "summary": entry.summary or "",
                        "details": entry.details or "",
                        "created_date": (
                            entry.created_date.isoformat() if entry.created_date else None
                        ),
                    }
                    for entry in audit_entries
                ],
                "source_chat_id": t.source_chat_id,
                "context_notes": t.context_notes or "",
            })

    @router.get("/tickets/workflows/{workflow_id}/tickets")
    async def get_workflow_tickets(workflow_id: int):
        """Return local tickets allocated to a workflow without starting it."""
        from distr.core.db.projects import Project

        def _load_payload():
            with get_session() as s:
                rows = (
                    s.query(KanbanTicket, KanbanLane, KanbanBoard)
                    .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                    .join(KanbanBoard, KanbanLane.board_id == KanbanBoard.id)
                    .filter(KanbanTicket.linked_workflow_id == workflow_id)
                    .order_by(KanbanTicket.workflow_queue_position.asc(), KanbanTicket.created_date.asc())
                    .all()
                )
                project_ids = {
                    int(pid)
                    for t, _lane, board in rows
                    for pid in [t.linked_project_id or board.default_project_id]
                    if pid
                }
                projects = {
                    p.id: p
                    for p in s.query(Project).filter(Project.id.in_(project_ids)).all()
                } if project_ids else {}
                payload = []
                for t, lane, board in rows:
                    effective_project_id = t.linked_project_id or board.default_project_id
                    payload.append({
                        "id": t.id,
                        "title": t.title,
                        "description": t.description or "",
                        "priority": t.priority or "medium",
                        "complexity": normalize_ticket_complexity(t.complexity),
                        "position": t.position,
                        "workflow_queue_position": t.workflow_queue_position or 0,
                        "workflow_status": t.workflow_status,
                        "linked_workflow_id": t.linked_workflow_id,
                        "linked_project_id": effective_project_id,
                        **_project_context_payload(
                            projects.get(effective_project_id) if effective_project_id else None,
                            "linked",
                        ),
                        **_project_context_payload(
                            projects.get(board.default_project_id) if board.default_project_id else None,
                            "board_default",
                        ),
                        "cli_route": (
                            _resolve_ticket_execution_route(
                                s,
                                {
                                    "ticket_id": t.id,
                                    "project_id": int(effective_project_id),
                                    "complexity": normalize_ticket_complexity(t.complexity),
                                },
                                allow_orchestrator_override=False,
                            )
                            if effective_project_id and projects.get(effective_project_id)
                            else {}
                        ),
                        "lane_id": lane.id,
                        "lane_name": lane.name,
                        "board_id": board.id,
                        "board_name": board.name,
                        "source_provider": t.source_provider,
                        "source_external_id": t.source_external_id,
                        "external_source": t.external_source,
                        "external_id": t.external_id,
                        "source_label": t.source_label,
                        "source_url": t.source_url,
                        "context_notes": t.context_notes or "",
                        "time_spent": t.time_spent or "",
                        "time_estimate": t.time_estimate or "",
                    })
                return payload

        return JSONResponse(await asyncio.to_thread(_load_payload))

    @router.put("/tickets/workflows/{workflow_id}/tickets/reorder")
    async def reorder_workflow_tickets(workflow_id: int, payload: WorkflowTicketReorder):
        """Persist queue order for tickets already allocated to this workflow."""
        with get_session() as s:
            for pos, ticket_id in enumerate(payload.ticket_ids or []):
                t = orm_get_by_id(s, KanbanTicket, ticket_id)
                if t and t.linked_workflow_id == workflow_id:
                    t.workflow_queue_position = pos
            return JSONResponse({"success": True})

    @router.delete("/tickets/workflows/{workflow_id}/tickets/{ticket_id}")
    async def remove_workflow_ticket(workflow_id: int, ticket_id: int):
        """Remove a queued ticket from a workflow when it has no active run."""
        from distr.core.db.workflow import AutoWorkflowRun

        with get_session() as s:
            active = (
                s.query(AutoWorkflowRun)
                .filter(
                    AutoWorkflowRun.workflow_id == workflow_id,
                    AutoWorkflowRun.ticket_id == ticket_id,
                    AutoWorkflowRun.status.in_(["running", "waiting"]),
                )
                .first()
            )
            if active:
                raise HTTPException(409, "Ticket has an active workflow run")
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t or t.linked_workflow_id != workflow_id:
                raise HTTPException(404, "Workflow ticket not found")
            t.linked_workflow_id = None
            t.workflow_queue_position = 0
            return JSONResponse({"success": True})

    @router.get("/tickets/tickets/{ticket_id}/audit-entries")
    async def get_ticket_audit_entries(ticket_id: int):
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            rows = (
                s.query(KanbanTicketAuditEntry)
                .filter(KanbanTicketAuditEntry.ticket_id == t.id)
                .order_by(KanbanTicketAuditEntry.created_date.desc())
                .all()
            )
            return JSONResponse(
                {
                    "ticket_id": t.id,
                    "entries": [
                        {
                            "id": row.id,
                            "run_id": row.run_id,
                            "step_id": row.step_id,
                            "step_result_id": row.step_result_id,
                            "execution_lane": row.execution_lane,
                            "status": row.status,
                            "final_verdict": row.final_verdict,
                            "summary": row.summary or "",
                            "details": row.details or "",
                            "created_date": row.created_date.isoformat() if row.created_date else None,
                        }
                        for row in rows
                    ],
                }
            )

    @router.post("/tickets/tickets/{ticket_id}/time-spent/add")
    async def add_ticket_time_spent(ticket_id: int, payload: TicketTimeSpentAddRequest):
        from distr.core.kanban.ticket_time_tracking import add_time_spent_seconds

        seconds = max(0, int(payload.seconds or 0))
        if seconds <= 0:
            raise HTTPException(422, "seconds must be greater than 0")
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            t.time_spent = add_time_spent_seconds(t.time_spent, seconds)
            try:
                s.add(KanbanTicketAuditEntry(
                    ticket_id=t.id,
                    execution_lane="cli",
                    status="completed",
                    summary=f"Added CLI time: {seconds}s",
                    details=payload.source or "workflow_cli",
                ))
            except Exception:
                pass
            s.commit()
            return JSONResponse({"success": True, "id": t.id, "time_spent": t.time_spent or ""})

    @router.get("/tickets/tickets/{ticket_id}/execution-sessions")
    async def get_ticket_execution_sessions(ticket_id: int):
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
        from distr.core.kanban.project_execution import list_execution_sessions_for_ticket

        return JSONResponse({
            "ticket_id": ticket_id,
            "sessions": list_execution_sessions_for_ticket(ticket_id),
        })

    @router.get("/tickets/workflows/{workflow_id}/execution-sessions")
    async def get_workflow_execution_sessions(workflow_id: int, limit: int = 50, active_only: bool = False):
        def _load_payload():
            from distr.core.db.workflow import AutoWorkflow
            with get_session() as s:
                wf = orm_get_by_id(s, AutoWorkflow, workflow_id)
                if not wf:
                    raise HTTPException(404, "Workflow not found")
            from distr.core.kanban.project_execution import list_execution_sessions_for_workflow

            return {
                "workflow_id": workflow_id,
                "sessions": list_execution_sessions_for_workflow(
                    workflow_id,
                    limit=clamp_limit(limit, default=50),
                    active_only=active_only,
                ),
            }

        return JSONResponse(await asyncio.to_thread(_load_payload))


    @router.get("/tickets/tickets/{ticket_id}/audit-report")
    async def get_ticket_audit_report(ticket_id: int):
        def _parse_iso(iso_value: Optional[str]):
            if not iso_value:
                return None
            try:
                return datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
            except Exception:
                return None

        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")

            rows = (
                s.query(KanbanTicketAuditEntry)
                .filter(KanbanTicketAuditEntry.ticket_id == t.id)
                .order_by(KanbanTicketAuditEntry.created_date.asc())
                .all()
            )
            serialized = [
                {
                    "id": row.id,
                    "run_id": row.run_id,
                    "step_id": row.step_id,
                    "step_result_id": row.step_result_id,
                    "execution_lane": row.execution_lane,
                    "status": row.status,
                    "final_verdict": row.final_verdict,
                    "summary": row.summary or "",
                    "details": row.details or "",
                    "created_date": row.created_date.isoformat() if row.created_date else None,
                }
                for row in rows
            ]

            runs_map = {}
            for entry in serialized:
                run_key = str(entry.get("run_id") if entry.get("run_id") is not None else "no_run")
                bucket = runs_map.setdefault(
                    run_key,
                    {
                        "run_id": entry.get("run_id"),
                        "entries": [],
                        "started_at": None,
                        "finished_at": None,
                        "total_duration_seconds": 0,
                        "step_breakdown": [],
                        "status_counts": {},
                    },
                )
                bucket["entries"].append(entry)

            report_runs = []
            for bucket in runs_map.values():
                entries = bucket["entries"]
                if not entries:
                    continue
                run_start = _parse_iso(entries[0].get("created_date"))
                run_end = _parse_iso(entries[-1].get("created_date"))
                bucket["started_at"] = entries[0].get("created_date")
                bucket["finished_at"] = entries[-1].get("created_date")
                if run_start and run_end:
                    bucket["total_duration_seconds"] = max(
                        0,
                        int((run_end - run_start).total_seconds()),
                    )

                for e in entries:
                    st = (e.get("status") or "unknown").strip().lower()
                    bucket["status_counts"][st] = int(bucket["status_counts"].get(st, 0)) + 1

                step_starts = {}
                step_rows = {}
                for e in entries:
                    step_id = e.get("step_id")
                    if step_id is None:
                        continue
                    stamp = _parse_iso(e.get("created_date"))
                    status = (e.get("status") or "").strip().lower()
                    key = str(step_id)
                    row = step_rows.setdefault(
                        key,
                        {
                            "step_id": step_id,
                            "attempts": 0,
                            "total_seconds": 0,
                            "wait_seconds": 0,
                            "statuses": [],
                        },
                    )
                    row["statuses"].append(status)
                    if status == "running":
                        step_starts[key] = stamp
                        row["attempts"] += 1
                        continue
                    start_dt = step_starts.get(key)
                    if start_dt and stamp:
                        elapsed = max(0, int((stamp - start_dt).total_seconds()))
                        row["total_seconds"] += elapsed
                        if status == "waiting":
                            row["wait_seconds"] += elapsed
                        step_starts.pop(key, None)
                bucket["step_breakdown"] = sorted(
                    step_rows.values(),
                    key=lambda x: int(x.get("step_id") or 0),
                )
                report_runs.append(bucket)

            report_runs.sort(
                key=lambda r: (r.get("started_at") or ""),
                reverse=True,
            )

            return JSONResponse(
                {
                    "ticket_id": t.id,
                    "ticket_title": t.title,
                    "total_entries": len(serialized),
                    "runs": report_runs,
                    "entries": list(reversed(serialized)),
                }
            )

    @router.delete("/tickets/tickets/{ticket_id}/audit-report")
    async def clear_ticket_audit_report(ticket_id: int):
        """Clear report-tab data by deleting audit history entries for a ticket."""
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            deleted = (
                s.query(KanbanTicketAuditEntry)
                .filter(KanbanTicketAuditEntry.ticket_id == t.id)
                .delete(synchronize_session=False)
            )
            s.commit()
            return JSONResponse(
                {
                    "ok": True,
                    "ticket_id": t.id,
                    "deleted_entries": int(deleted or 0),
                }
            )

    @router.put("/tickets/tickets/{ticket_id}")
    async def update_ticket(ticket_id: int, payload: TicketUpdate):
        if not _is_valid_time_tracking_value(payload.time_estimate):
            raise HTTPException(422, "Invalid time_estimate format. Use values like '30m', '2h', or '1d 3h'.")
        if not _is_valid_time_tracking_value(payload.time_spent):
            raise HTTPException(422, "Invalid time_spent format. Use values like '30m', '2h', or '1d 3h'.")
        update_notify = None
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            fields_set = getattr(payload, "model_fields_set", getattr(payload, "__fields_set__", set()))
            if payload.title is not None:
                t.title = payload.title
            if payload.description is not None:
                t.description = payload.description
            if payload.priority is not None:
                t.priority = payload.priority
            if payload.complexity is not None:
                t.complexity = resolve_ticket_complexity(
                    t.title or "",
                    t.description or "",
                    requested=payload.complexity,
                )
            response_ticket_id = ticket_id
            if "linked_workflow_id" in fields_set or "linked_project_id" in fields_set:
                lane = orm_get_by_id(s, KanbanLane,t.lane_id) if t.lane_id else None
                board = orm_get_by_id(s, KanbanBoard,lane.board_id) if lane else None
                if "linked_workflow_id" in fields_set:
                    if payload.linked_workflow_id and t.linked_workflow_id and t.linked_workflow_id != payload.linked_workflow_id:
                        from distr.core.db.workflow import AutoWorkflow

                        linked_workflow_exists = (
                            s.query(AutoWorkflow.id)
                            .filter(AutoWorkflow.id == int(t.linked_workflow_id))
                            .first()
                        )
                        if linked_workflow_exists:
                            existing_queue_copy = _find_existing_external_copy(
                                s,
                                "database",
                                str(t.id),
                                board_id=board.id if board else None,
                                workflow_id=payload.linked_workflow_id,
                            )
                            if existing_queue_copy:
                                return JSONResponse({"success": True, "id": existing_queue_copy.id, "reused": True})
                            max_lane_position = max([item.position for item in lane.tickets], default=-1) if lane else (t.position or 0)
                            queue_copy = KanbanTicket(
                                lane_id=t.lane_id,
                                title=t.title or "",
                                description=t.description or "",
                                priority=t.priority or "medium",
                                complexity=resolve_ticket_complexity(t.title or "", t.description or "", requested=t.complexity),
                                time_estimate=t.time_estimate or "",
                                time_spent=t.time_spent or "",
                                position=max_lane_position + 1,
                                external_source="database",
                                external_id=str(t.id),
                                source_provider="database",
                                source_external_id=str(t.id),
                                source_label="database",
                                linked_workflow_id=payload.linked_workflow_id,
                                linked_project_id=payload.linked_project_id or t.linked_project_id or (board.default_project_id if board else None),
                                # A chat can only be the source of one canonical
                                # ticket. Queue copies must remain unbound so a
                                # workflow relink cannot violate the unique
                                # source_chat_id constraint.
                                source_chat_id=None,
                            )
                            s.add(queue_copy)
                            s.flush()
                            response_ticket_id = queue_copy.id
                            t = queue_copy
                        else:
                            t.workflow_queue_position = 0
                    # Empty selection clears the link; workflows are chosen in-thread.
                    t.linked_workflow_id = (
                        payload.linked_workflow_id
                        if payload.linked_workflow_id is not None
                        else None
                    )
                    if t.linked_workflow_id and not t.workflow_queue_position:
                        max_pos = (
                            s.query(KanbanTicket.workflow_queue_position)
                            .filter(KanbanTicket.linked_workflow_id == t.linked_workflow_id)
                            .order_by(KanbanTicket.workflow_queue_position.desc())
                            .first()
                        )
                        t.workflow_queue_position = ((max_pos[0] if max_pos and max_pos[0] is not None else -1) + 1)
                if "linked_project_id" in fields_set:
                    # Empty selection in UI means "inherit from board default".
                    t.linked_project_id = (
                        payload.linked_project_id
                        if payload.linked_project_id is not None
                        else (board.default_project_id if board else None)
                    )
            if payload.linked_snippet_id is not None:
                t.linked_snippet_id = payload.linked_snippet_id
            if payload.linked_action_id is not None:
                t.linked_action_id = payload.linked_action_id
            if payload.time_estimate is not None:
                t.time_estimate = payload.time_estimate.strip() if isinstance(payload.time_estimate, str) else payload.time_estimate
            if payload.time_spent is not None:
                t.time_spent = payload.time_spent.strip() if isinstance(payload.time_spent, str) else payload.time_spent
            if payload.lane_id is not None:
                from distr.core.kanban.lane_history import (
                    is_complete_lane_name,
                    lane_name,
                    record_lane_change,
                )
                new_lane = orm_get_by_id(s, KanbanLane, payload.lane_id)
                if not new_lane:
                    raise HTTPException(404, "Lane not found")
                if is_complete_lane_name(new_lane.name):
                    raise HTTPException(
                        403,
                        "Tickets can only be moved to Complete from the board. Drag the card into Complete there.",
                    )
                old_name = lane_name(s, t.lane_id)
                if int(t.lane_id or 0) != int(payload.lane_id):
                    old_lane = s.get(KanbanLane, t.lane_id)
                    try:
                        require_validation_lane(t.id, new_lane.name, previous_lane=old_name,
                                                board_id=old_lane.board_id if old_lane else None,
                                                project_id=t.linked_project_id, ticket=t)
                    except ValidationBlocked as exc:
                        raise HTTPException(409, str(exc)) from exc
                    record_lane_change(
                        s, int(t.id),
                        from_lane=old_name, to_lane=new_lane.name,
                        actor="system", reason="ticket_update", source="http_update",
                    )
                    update_notify = {"from_lane": old_name, "to_lane": new_lane.name}
                t.lane_id = payload.lane_id
            if payload.position is not None:
                t.position = payload.position
            if payload.workflow_queue_position is not None:
                t.workflow_queue_position = payload.workflow_queue_position
            if "source_chat_id" in fields_set:
                t.source_chat_id = payload.source_chat_id
            if "context_notes" in fields_set:
                t.context_notes = payload.context_notes or ""
            _apply_ticket_source_fields(t, payload)
            if payload.title is not None and t.source_chat_id:
                from distr.core.workflow.development_threads import synchronize_linked_ticket_title

                synchronize_linked_ticket_title(s, t)
            # For local tickets linked to external providers, keep external card/issue in sync immediately on save.
            if payload.title is not None or payload.description is not None or payload.time_estimate is not None or payload.time_spent is not None:
                _sync_local_ticket_to_external(
                    source=t.external_source,
                    external_id=t.external_id,
                    title=t.title or "",
                    description=t.description or "",
                    time_estimate=t.time_estimate,
                    time_spent=t.time_spent,
                )
            try:
                from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                hook_ensure_workspace("tickets", ticket_id, reason="update_ticket")
            except Exception:
                pass
            result = JSONResponse({"success": True, "id": response_ticket_id})
        if update_notify:
            try:
                from distr.core.kanban.ticket_chat_notify import notify_source_chat_ticket_moved

                notify_source_chat_ticket_moved(
                    ticket_id,
                    board_name="",
                    to_lane_name=update_notify["to_lane"],
                    from_lane_name=update_notify["from_lane"],
                    reason="automation",
                )
            except Exception:
                logger.debug("update_ticket: chat notify failed", exc_info=True)
        return result

    @router.get("/tickets/tickets/{ticket_id}/validation")
    async def get_ticket_validation(ticket_id: int):
        from distr.core.kanban.legacy_packet_recovery import describe_legacy_packet_recovery
        from distr.core.kanban.released_evidence import read_verified_release

        with get_session() as s:
            ticket = s.get(KanbanTicket, ticket_id)
            if ticket is None:
                raise HTTPException(404, "Ticket not found")
            lane = s.get(KanbanLane, ticket.lane_id)
            board = s.get(KanbanBoard, lane.board_id) if lane else None
            project_id = ticket.linked_project_id or (board.default_project_id if board else None)
            result = inspect_ticket_validation(ticket_id, board_id=board.id if board else None, project_id=project_id)
            verified_release = None
            if board and not board.archived:
                scope = {"board_id": board.id, "project_id": project_id}
                receipt = read_verified_release(ticket, **scope) or read_verified_release(ticket, **scope, target="qa")
                if receipt:
                    verified_release = {key: receipt[key] for key in ("revision", "target", "recorded_at")}
            if result and board and not board.archived:
                recovery = describe_legacy_packet_recovery(
                    s, ticket, board_id=board.id, project_id=project_id, packet_sha256=result.get("packet_sha256"),
                )
                if recovery is not None:
                    result["legacy_recovery"] = recovery
        if result:
            result.pop("acceptance", None)
        response = {"ticket_id": ticket_id, "validation": result}
        if verified_release is not None:
            response["verified_release"] = verified_release
        return JSONResponse(response)

    @router.post("/tickets/tickets/{ticket_id}/validation/prepare-fresh-run")
    async def prepare_fresh_ticket_validation(ticket_id: int, request: Request):
        from distr.core.db import Chat
        from distr.core.kanban.lane_history import request_is_human_board_ui
        from distr.core.kanban.legacy_packet_recovery import authorize_legacy_packet_recovery
        from distr.gui.web.routes.dev_approvals import _require_user_click

        _require_user_click(request)
        if not request_is_human_board_ui(request):
            raise HTTPException(403, "Recovery must come from the ticket board.")
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(422, "A linked owner turn and the reviewed packet digest are required.") from exc
        if (not isinstance(body, dict) or type(body.get("turn_id")) is not int
                or not isinstance(body.get("packet_sha256"), str)):
            raise HTTPException(422, "A linked owner turn and the reviewed packet digest are required.")
        with get_session() as s:
            ticket = s.get(KanbanTicket, ticket_id)
            if ticket is None:
                raise HTTPException(404, "Ticket not found")
            board = s.get(KanbanBoard, ticket.lane.board_id) if ticket.lane else None
            project_id = ticket.linked_project_id or (board.default_project_id if board else None)
            if not board or board.archived or project_id is None:
                raise HTTPException(409, "The ticket must have a local board and linked project.")
            try:
                result = authorize_legacy_packet_recovery(
                    s, ticket, board_id=board.id, project_id=project_id,
                    turn=s.get(Chat, body["turn_id"]), packet_sha256=body["packet_sha256"],
                )
            except ValidationBlocked as exc:
                raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"success": True, **result})

    @router.post("/tickets/tickets/{ticket_id}/validation/accept")
    async def accept_ticket_validation(ticket_id: int, request: Request):
        from distr.core.db import Chat
        from distr.core.kanban.lane_history import is_complete_lane_name, request_is_human_board_ui
        from distr.gui.web.routes.dev_approvals import _require_user_click

        _require_user_click(request)
        if not request_is_human_board_ui(request):
            raise HTTPException(403, "Acceptance must come from the ticket board.")
        try:
            body = await request.json()
        except ValueError as exc:
            raise HTTPException(422, "A linked owner turn is required.") from exc
        if not isinstance(body, dict) or type(body.get("turn_id")) is not int or (
            body.get("gate") is not None and body["gate"] not in ("G1", "G2", "G3", "G4", "G5")
        ):
            raise HTTPException(422, "A linked owner turn and, for an override, one gate are required.")
        with get_session() as s:
            ticket = s.get(KanbanTicket, ticket_id)
            if ticket is None:
                raise HTTPException(404, "Ticket not found")
            lane = s.get(KanbanLane, ticket.lane_id)
            board = s.get(KanbanBoard, lane.board_id) if lane else None
            if not board or str(lane.name or "").strip().lower() in {"backlog", "to do", "todo", "queued"}:
                raise HTTPException(409, "A Backlog ticket cannot be accepted.")
            complete_lane = next((item for item in s.query(KanbanLane).filter_by(board_id=board.id).all()
                                  if is_complete_lane_name(item.name)), None)
            if complete_lane is None:
                raise HTTPException(409, "This board has no Complete lane.")
            if body.get("gate") is None and not (is_complete_lane_name(lane.name) or str(lane.name).strip().lower()
                                                   in {"qa", "qa / assess", "qa/assess", "review", "testing"}):
                raise HTTPException(409, "The independently verified ticket must enter QA before acceptance.")
            turn = s.get(Chat, body["turn_id"])
            try:
                result = record_ticket_acceptance(ticket_id, board_id=board.id,
                                                  project_id=ticket.linked_project_id or board.default_project_id,
                                                  source_chat_id=ticket.source_chat_id, turn=turn, gate=body.get("gate"))
            except ValidationBlocked as exc:
                raise HTTPException(409, str(exc)) from exc
            if ticket.lane_id == complete_lane.id:
                return JSONResponse({"success": True, "label": result["label"]})
            lane_id = complete_lane.id
        await move_ticket(ticket_id, TicketMove(lane_id=lane_id, position=0, reason=result["label"]), request)
        return JSONResponse({"success": True, "label": result["label"]})

    @router.put("/tickets/tickets/{ticket_id}/move")
    async def move_ticket(ticket_id: int, payload: TicketMove, request: Request):
        notify_ctx = None
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            lane = orm_get_by_id(s, KanbanLane,payload.lane_id)
            if not lane:
                raise HTTPException(404, "Lane not found")
            from distr.core.kanban.lane_history import (
                is_complete_lane_name,
                record_lane_change,
                request_is_human_board_ui,
            )
            old_lane_id = t.lane_id
            old_lane = orm_get_by_id(s, KanbanLane,old_lane_id)
            source_board_id = old_lane.board_id if old_lane else None
            target_board_id = lane.board_id
            old_lane_name = old_lane.name if old_lane else ""
            board_name = ""
            if old_lane:
                bd = orm_get_by_id(s, KanbanBoard,old_lane.board_id)
                board_name = bd.name if bd else ""
            new_lane_name = lane.name
            if is_complete_lane_name(new_lane_name) and not request_is_human_board_ui(request):
                raise HTTPException(
                    403,
                    "Only you can move a ticket to Complete. Drag the card into Complete on the board.",
                )
            if old_lane_id != payload.lane_id:
                try:
                    require_validation_lane(t.id, new_lane_name, previous_lane=old_lane_name,
                                            board_id=source_board_id, project_id=t.linked_project_id, ticket=t)
                except ValidationBlocked as exc:
                    raise HTTPException(409, str(exc)) from exc
                notify_ctx = {
                    "board_name": board_name,
                    "from_lane_name": old_lane_name or None,
                    "to_lane_name": new_lane_name,
                }
                record_lane_change(
                    s, int(t.id),
                    from_lane=old_lane_name or None, to_lane=new_lane_name,
                    actor="user" if request_is_human_board_ui(request) else "system",
                    reason=payload.reason.strip() or ("board_move" if request_is_human_board_ui(request) else "http_move"),
                    source="http_move", publish_change=False,
                )
            t.lane_id = payload.lane_id
            t.position = payload.position
            # Reorder siblings
            siblings = s.query(KanbanTicket).filter(
                KanbanTicket.lane_id == payload.lane_id,
                KanbanTicket.id != ticket_id
            ).order_by(KanbanTicket.position).all()
            for i, sib in enumerate(siblings):
                new_pos = i if i < payload.position else i + 1
                sib.position = new_pos
        from distr.core.kanban.realtime import publish_ticket_move

        publish_ticket_move(ticket_id=ticket_id, source_board_id=source_board_id, target_board_id=target_board_id)
        if notify_ctx:
            try:
                from distr.core.kanban.ticket_chat_notify import notify_source_chat_ticket_moved

                notify_source_chat_ticket_moved(
                    ticket_id,
                    board_name=notify_ctx["board_name"],
                    to_lane_name=notify_ctx["to_lane_name"],
                    from_lane_name=notify_ctx["from_lane_name"],
                    reason="manual",
                )
            except Exception:
                logger.debug("move_ticket: chat notify failed", exc_info=True)
            from distr.core.kanban.ticket_work_thread import apply_ticket_lane_time

            apply_ticket_lane_time(ticket_id, notify_ctx["to_lane_name"])
        try:
            from distr.core.workspace_memory.lifecycle import handoff_ticket_lane_done, hook_ensure_workspace

            hook_ensure_workspace("tickets", ticket_id, reason="move_ticket")
            done_lane = (new_lane_name or "").strip().lower()
            if done_lane and any(token in done_lane for token in ("done", "complete", "closed", "shipped")):
                handoff_ticket_lane_done(
                    ticket_id=ticket_id,
                    lane_name=new_lane_name or "",
                    summary=f"Ticket moved to {new_lane_name}.",
                )
        except Exception:
            pass
        return JSONResponse({"success": True})


    @router.get("/tickets/tickets/{ticket_id}/lane-history")
    async def ticket_lane_history(ticket_id: int, limit: int = 50):
        """Read-only history of lane changes for one ticket. created_at is UTC."""
        from distr.core.kanban.lane_history import list_lane_history

        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            entries = list_lane_history(s, int(ticket_id), limit=clamp_limit(limit, default=50))
            return JSONResponse({"success": True, "ticket_id": int(ticket_id), "entries": entries})


    @router.delete("/tickets/tickets/{ticket_id}")
    async def delete_ticket(ticket_id: int, delete_thread: bool = False):
        deleted_thread_id: Optional[int] = None
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            linked_chat_id = int(t.source_chat_id) if t.source_chat_id is not None else None

            # Clear snapshot_group for ALL messages linked to this ticket
            grouped = s.query(WhatsAppMessage).filter(_whatsapp_snapshot_group_filter(ticket_id)).all()
            for msg in grouped:
                msg.snapshot_group = None
                msg.processed = False
                msg.processed_date = None

            # Also clear the direct whatsapp_message_id link
            if t.whatsapp_message_id:
                wa_msg = orm_get_by_id(s, WhatsAppMessage,t.whatsapp_message_id)
                if wa_msg:
                    wa_msg.snapshot_group = None
                    wa_msg.processed = False
                    wa_msg.processed_date = None

            # Preserve historical runs/sessions while severing the reusable
            # integer ticket id. SQLite may assign this id to a future ticket;
            # leaving ledger rows attached leaks old execution history into it.
            from distr.core.db import Chat
            from distr.core.db.kanban import KanbanTicketAuditEntry, ProjectExecutionSession
            from distr.core.db.orchestrator import (
                OrchestratorCorrectionAttempt,
                OrchestratorEvent,
                OrchestratorValidationRecord,
            )
            from distr.core.db.workflow import AutoWorkflowRun, DevelopmentWorkItem

            s.query(ProjectExecutionSession).filter(
                ProjectExecutionSession.ticket_id == ticket_id
            ).update({ProjectExecutionSession.ticket_id: None}, synchronize_session=False)
            s.query(OrchestratorEvent).filter(
                OrchestratorEvent.ticket_id == ticket_id
            ).update({OrchestratorEvent.ticket_id: None}, synchronize_session=False)
            s.query(OrchestratorValidationRecord).filter(
                OrchestratorValidationRecord.ticket_id == ticket_id
            ).update({OrchestratorValidationRecord.ticket_id: None}, synchronize_session=False)
            s.query(OrchestratorCorrectionAttempt).filter(
                OrchestratorCorrectionAttempt.ticket_id == ticket_id
            ).update({OrchestratorCorrectionAttempt.ticket_id: None}, synchronize_session=False)
            s.query(AutoWorkflowRun).filter(
                AutoWorkflowRun.ticket_id == ticket_id
            ).update({AutoWorkflowRun.ticket_id: None}, synchronize_session=False)
            s.query(KanbanTicket).filter(
                KanbanTicket.parent_ticket_id == ticket_id
            ).update({KanbanTicket.parent_ticket_id: None}, synchronize_session=False)
            s.query(KanbanTicketAuditEntry).filter(
                KanbanTicketAuditEntry.ticket_id == ticket_id
            ).delete(synchronize_session=False)

            if linked_chat_id and delete_thread:
                from distr.core.chat import cleanup_chat_dependencies

                from distr.core.workflow.development_threads import is_development_thread

                linked_chat = s.get(Chat, linked_chat_id)
                # Only Development threads cascade; agent conversations are never
                # deleted from a ticket delete.
                if (
                    linked_chat is not None
                    and linked_chat.parent_id is None
                    and is_development_thread(s, linked_chat)
                ):
                    cleanup_chat_dependencies(
                        s,
                        linked_chat_id,
                        delete_owned_ticket=False,
                        delete_owned_workflows=True,
                    )
                    s.delete(linked_chat)
                    deleted_thread_id = linked_chat_id
            elif linked_chat_id:
                work_item = (
                    s.query(DevelopmentWorkItem)
                    .filter(DevelopmentWorkItem.chat_id == linked_chat_id)
                    .first()
                )
                if work_item is not None:
                    work_item.identity_key = f"chat:{linked_chat_id}"
                    work_item.local_ticket_id = None
                    work_item.ticket_key = None
                    work_item.ticket_lane = None
                linked_chat = s.get(Chat, linked_chat_id)
                if linked_chat is not None:
                    try:
                        params = json.loads(linked_chat.params or "{}")
                    except (TypeError, ValueError, json.JSONDecodeError):
                        params = {}
                    development = params.get("development") if isinstance(params.get("development"), dict) else {}
                    development["ticket_id"] = None
                    for key in ("board_ticket_key", "board_ticket_title", "board_ticket_lane"):
                        development.pop(key, None)
                    params["development"] = development
                    linked_chat.params = json.dumps(params, ensure_ascii=False)

            s.delete(t)
            s.commit()
        from distr.core.workspace_memory.lifecycle import hook_remove_workspace

        hook_remove_workspace("tickets", ticket_id)
        if deleted_thread_id is not None:
            from distr.core.chat import remove_chat_transcript_audit_events

            remove_chat_transcript_audit_events(deleted_thread_id)
        try:
            from distr.core.kanban.realtime import publish_kanban_changed

            publish_kanban_changed(ticket_id=int(ticket_id), event="ticket_deleted")
        except Exception:
            pass
        return JSONResponse({"success": True, "deleted_thread_id": deleted_thread_id})

    # ── Ticket Files ──

    @router.post("/tickets/tickets/{ticket_id}/files")
    async def upload_ticket_file(ticket_id: int, file: UploadFile = File(...)):
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            upload_dir = os.path.join(KANBAN_UPLOADS_DIR, str(ticket_id))
            os.makedirs(upload_dir, exist_ok=True)
            safe_name = os.path.basename(file.filename or "file")
            dest = os.path.join(upload_dir, safe_name)
            content = await file.read()
            with open(dest, "wb") as f:
                f.write(content)
            rec = KanbanTicketFile(ticket_id=ticket_id, filename=safe_name, file_path=dest)
            s.add(rec)
            s.flush()
            return JSONResponse({"success": True, **_ticket_file_payload(ticket_id, rec)})

    @router.post("/tickets/tickets/{ticket_id}/attach-file")
    async def attach_existing_file(ticket_id: int, payload: dict):
        """Attach an existing file (e.g. WhatsApp media) to a ticket by path."""
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            filename = payload.get("filename", "attachment")
            file_path = payload.get("file_path", "")
            description = payload.get("description", "")
            if not file_path or not os.path.exists(file_path):
                raise HTTPException(400, "File not found")
            rec = KanbanTicketFile(
                ticket_id=ticket_id,
                filename=filename,
                file_path=file_path,
                description=description,
            )
            s.add(rec)
            s.flush()
            return JSONResponse({"success": True, **_ticket_file_payload(ticket_id, rec)})

    @router.post("/tickets/tickets/{ticket_id}/attach-whatsapp-media")
    async def attach_whatsapp_media(ticket_id: int, request: Request):
        """Attach WhatsApp media from a message to a ticket."""
        body = await request.json()
        message_id = body.get("message_id")
        if not message_id:
            return JSONResponse({"error": "message_id required"}, status_code=400)

        with get_session() as s:
            ticket = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not ticket:
                raise HTTPException(404, "Ticket not found")

            msg = orm_get_by_id(s, WhatsAppMessage,message_id)
            if not msg or not msg.media_local_path:
                return JSONResponse({"success": True, "attached": False, "reason": "No media"})

            wa_src = resolve_whatsapp_media_disk_path(msg.media_local_path)
            # Check if file exists
            if not wa_src or not os.path.exists(wa_src):
                return JSONResponse({"success": True, "attached": False, "reason": "File not found"})

            # Add attachment to ticket
            from shutil import copy2
            import uuid
            ext = os.path.splitext(wa_src)[1] or ""
            dest_name = f"wa_{msg.id}_{uuid.uuid4().hex[:8]}{ext}"
            dest_dir = os.path.join(DB_DIR, "ticket_files", str(ticket_id))
            os.makedirs(dest_dir, exist_ok=True)
            dest_path = os.path.join(dest_dir, dest_name)
            copy2(wa_src, dest_path)

            # Add to ticket files
            tf = KanbanTicketFile(
                ticket_id=ticket_id,
                filename=msg.media_filename or dest_name,
                file_path=dest_path,
                description=f"WhatsApp {msg.media_type}" if msg.media_type else "WhatsApp media"
            )
            s.add(tf)
            s.commit()

            return JSONResponse({
                "success": True,
                "attached": True,
                **_ticket_file_payload(ticket_id, tf),
            })


    @router.get("/tickets/tickets/{ticket_id}/files/{file_id}/content")
    async def view_ticket_file(ticket_id: int, file_id: int):
        """Serve a ticket attachment for inline preview or browser download."""
        with get_session() as s:
            rec = s.query(KanbanTicketFile).filter_by(id=file_id, ticket_id=ticket_id).first()
            if not rec:
                raise HTTPException(404, "File not found")
            file_path = os.path.realpath(rec.file_path or "")
            if not file_path or not os.path.exists(file_path):
                raise HTTPException(404, "File missing on disk")
            filename = os.path.basename(rec.filename or file_path) or "attachment"
            media_type = mimetypes.guess_type(filename)[0] or mimetypes.guess_type(file_path)[0] or "application/octet-stream"
            return FileResponse(
                file_path,
                media_type=media_type,
                filename=filename,
                content_disposition_type="inline",
            )


    @router.delete("/tickets/tickets/{ticket_id}/files/{file_id}")
    async def delete_ticket_file(ticket_id: int, file_id: int):
        with get_session() as s:
            f = s.query(KanbanTicketFile).filter_by(id=file_id, ticket_id=ticket_id).first()
            if not f:
                raise HTTPException(404, "File not found")
            try:
                if os.path.exists(f.file_path):
                    os.remove(f.file_path)
            except Exception:
                pass
            s.delete(f)
            return JSONResponse({"success": True})

    # ── Ticket Links ──

    @router.post("/tickets/tickets/{ticket_id}/links")
    async def add_ticket_link(ticket_id: int, payload: LinkCreate):
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            link = KanbanTicketLink(ticket_id=ticket_id, title=payload.title, url=payload.url)
            s.add(link)
            s.flush()
            return JSONResponse({"success": True, "id": link.id})

    @router.delete("/tickets/tickets/{ticket_id}/links/{link_id}")
    async def delete_ticket_link(ticket_id: int, link_id: int):
        with get_session() as s:
            link = s.query(KanbanTicketLink).filter_by(id=link_id, ticket_id=ticket_id).first()
            if not link:
                raise HTTPException(404, "Link not found")
            s.delete(link)
            return JSONResponse({"success": True})

    # ── Ticket Todos ──

    @router.post("/tickets/tickets/{ticket_id}/todos")
    async def add_ticket_todo(ticket_id: int, payload: TodoCreate):
        with get_session() as s:
            t = orm_get_by_id(s, KanbanTicket,ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")
            max_pos = max([td.position for td in t.todos], default=-1)
            todo = KanbanTicketTodo(ticket_id=ticket_id, text=payload.text, position=max_pos + 1)
            s.add(todo)
            s.flush()
            return JSONResponse({"success": True, "id": todo.id})

    @router.put("/tickets/tickets/{ticket_id}/todos/{todo_id}")
    async def update_ticket_todo(ticket_id: int, todo_id: int, payload: TodoUpdate):
        with get_session() as s:
            todo = s.query(KanbanTicketTodo).filter_by(id=todo_id, ticket_id=ticket_id).first()
            if not todo:
                raise HTTPException(404, "Todo not found")
            if payload.text is not None:
                todo.text = payload.text
            if payload.done is not None:
                todo.done = payload.done
            return JSONResponse({"success": True})

    @router.delete("/tickets/tickets/{ticket_id}/todos/{todo_id}")
    async def delete_ticket_todo(ticket_id: int, todo_id: int):
        with get_session() as s:
            todo = s.query(KanbanTicketTodo).filter_by(id=todo_id, ticket_id=ticket_id).first()
            if not todo:
                raise HTTPException(404, "Todo not found")
            s.delete(todo)
            return JSONResponse({"success": True})

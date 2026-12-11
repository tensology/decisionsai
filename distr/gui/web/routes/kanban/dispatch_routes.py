"""Ticket orchestration engagement, workflow dispatch, and CLI execution routes."""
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
    yaml_scalar as _yaml_scalar,
)
from distr.gui.web.routes.kanban.schemas import (
    EngageOrchestratorRequest,
    SendToCliRequest,
    SendToWorkflowRequest,
    SpawnWorkflowForTicketRequest,
)
from distr.gui.web.routes.kanban.external_sync import (
    _download_jira_issue_attachments_for_project,
    _download_trello_card_attachments_for_project,
    _html_to_plain_ticket_description,
    _import_attachments_for_orchestrator_engagement,
    _project_context_payload,
    _schedule_orchestrator_attachment_followup,
)
from distr.gui.web.routes.kanban.external_board_cache import (
    _external_board_detail_cache_key,
    _BOARD_DETAIL_CACHE,
    _BOARD_DETAIL_LOCK,
)
from distr.gui.web.routes.kanban.whatsapp_intake import (
    _ensure_whatsapp_messages_enriched,
)

def _send_ticket_to_project_impl(s, ticket_id: int) -> JSONResponse:
    t = orm_get_by_id(s, KanbanTicket, ticket_id)
    if not t:
        logger.warning("send-to-project: ticket not found ticket_id=%s", ticket_id)
        raise HTTPException(404, "Ticket not found")

    # Resolve project: ticket-level first, then board-level default
    project_id = t.linked_project_id
    if not project_id:
        lane = orm_get_by_id(s, KanbanLane, t.lane_id)
        if lane:
            board = orm_get_by_id(s, KanbanBoard, lane.board_id)
            if board:
                project_id = board.default_project_id

    if not project_id:
        logger.warning(
            "send-to-project: no project linked ticket_id=%s lane_id=%s",
            ticket_id,
            t.lane_id,
        )
        raise HTTPException(400, "No project linked to this ticket or its board")

    from distr.core.db.projects import Project
    project = orm_get_by_id(s, Project, project_id)
    if not project:
        logger.warning("send-to-project: project row missing ticket_id=%s project_id=%s", ticket_id, project_id)
        raise HTTPException(404, "Linked project not found")
    if not project.folder_location:
        logger.warning(
            "send-to-project: project has no folder_location ticket_id=%s project_id=%s name=%s",
            ticket_id,
            project_id,
            project.name,
        )
        raise HTTPException(400, f"Project '{project.name}' has no folder location set")

    proj_root = os.path.abspath(os.path.expanduser(project.folder_location.strip()))
    if not os.path.isdir(proj_root):
        logger.warning(
            "send-to-project: project folder not a directory ticket_id=%s path=%r",
            ticket_id,
            proj_root,
        )
        raise HTTPException(
            400,
            f"Project folder is missing or not a directory: {proj_root!r}. "
            "Fix the project path in Projects, then try again.",
        )

    # Build the markdown ticket file
    tickets_folder = os.path.join(proj_root, ".tickets")
    try:
        os.makedirs(tickets_folder, exist_ok=True)
    except OSError as e:
        logger.exception("send-to-project: cannot create .tickets under %s", proj_root)
        raise HTTPException(500, f"Cannot create .tickets folder: {e}") from e

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    ticket_filename = f"ticket_{timestamp}.md"
    ticket_path = os.path.join(tickets_folder, ticket_filename)

    # Gather sub-items (null-safe strings for markdown)
    todos_md = ""
    if t.todos:
        todos_md = "\n## Checklist\n"
        for td in t.todos:
            mark = "x" if td.done else " "
            todos_md += f"- [{mark}] {(td.text or '').strip()}\n"

    links_md = ""
    if t.links:
        links_md = "\n## Links\n"
        for lk in t.links:
            lt = (lk.title or "").strip() or "link"
            lu = (lk.url or "").strip()
            links_md += f"- [{lt}]({lu})\n"

    files_md = ""
    if t.files:
        files_md = "\n## Attached Files\n"
        for fl in t.files:
            fn = (fl.filename or "").strip() or "file"
            fp = (fl.file_path or "").strip()
            files_md += f"- {fn} (`{fp}`)\n"

    desc_raw = t.description or ""
    try:
        desc_body = (
            _html_to_plain_ticket_description(desc_raw)
            if "<" in desc_raw
            else (desc_raw.strip() or "(no description)")
        )
    except Exception as e:
        logger.warning("send-to-project: description plain-text failed: %s", e)
        desc_body = desc_raw.strip() or "(no description)"
    import_md = ""
    import_warn: Optional[str] = None
    ext_src = (t.external_source or "").lower().strip()
    ext_id = (t.external_id or "").strip()
    if ext_src in ("jira", "trello") and ext_id:
        try:
            if ext_src == "jira":
                import_md, import_warn = _download_jira_issue_attachments_for_project(
                    proj_root, timestamp, ext_id
                )
            else:
                import_md, import_warn = _download_trello_card_attachments_for_project(
                    proj_root, timestamp, ext_id
                )
        except Exception as e:
            logger.exception("send-to-project: attachment import failed (continuing) ticket_id=%s", ticket_id)
            import_md = f"\n## Attachments\n_(import failed before ticket write: {e})_\n"
    if import_warn:
        logger.warning(
            "send-to-project: attachment import note ticket_id=%s ext=%s/%s: %s",
            ticket_id,
            ext_src,
            ext_id,
            import_warn,
        )

    content = f"""---
id: ticket_{timestamp}
title: {_yaml_scalar(t.title or "")}
project: {_yaml_scalar(project.name or "")}
created: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
priority: {_yaml_scalar(t.priority or "medium")}
status: open
source: kanban_ticket_{t.id}
---

## Description
{desc_body}
{import_md}{todos_md}{links_md}{files_md}
## Context
- **Project:** {project.name} (ID: {project.id})
- **Folder:** `{proj_root}`
- **Kanban Ticket ID:** {t.id}

---
*Sent from Ticket Board via DecisionsAI*
"""

    try:
        with open(ticket_path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        logger.exception("send-to-project: failed to write %s", ticket_path)
        raise HTTPException(500, f"Failed to write ticket file: {e}") from e

    logger.info(
        "send-to-project: ok ticket_id=%s project_id=%s path=%s content_bytes=%s",
        t.id,
        project.id,
        ticket_path,
        len(content.encode("utf-8")),
    )
    return JSONResponse({
        "success": True,
        "file_path": ticket_path,
        "project_name": project.name,
    })


def _resolve_ticket_cli_context(s, ticket_id: int, *, include_instruction: bool = True):
    t = orm_get_by_id(s, KanbanTicket,ticket_id)
    if not t:
        raise HTTPException(404, "Ticket not found")

    title = t.title
    description = t.description or ""
    tid = t.id

    project_id = t.linked_project_id
    if not project_id:
        lane = orm_get_by_id(s, KanbanLane,t.lane_id)
        if lane:
            board = orm_get_by_id(s, KanbanBoard,lane.board_id)
            if board:
                project_id = board.default_project_id

    if not project_id:
        raise HTTPException(400, "No project linked to this ticket or its board")

    from distr.core.db.projects import Project
    project = orm_get_by_id(s, Project, project_id)
    if project is None:
        raise HTTPException(
            400, f"Linked project #{project_id} no longer exists. Relink the ticket or its board to an existing project.",
        )
    if project.deleted_at is not None:
        raise HTTPException(
            400, f"Linked project #{project_id} has been removed from active work. Restore or relink the project before dispatch.",
        )
    if not project.folder_location:
        raise HTTPException(400, "Project has no folder location set")

    folder = project.folder_location
    project_name = project.name
    complexity = normalize_ticket_complexity(t.complexity)

    from distr.core.kanban.ticket_cli_context import build_kanban_ticket_cli_instruction

    instruction = ""
    if include_instruction:
        instruction = build_kanban_ticket_cli_instruction(
            s,
            tid,
            project_name=project_name,
            project_folder=folder or "",
            project_id=project_id,
        )
    return {
        "ticket": t,
        "title": title,
        "description": description,
        "ticket_id": tid,
        "project": project,
        "project_id": project_id,
        "project_name": project_name,
        "folder": folder,
        "complexity": complexity,
        "instruction": instruction,
        "board": (
            orm_get_by_id(s, KanbanBoard, lane.board_id)
            if (lane := orm_get_by_id(s, KanbanLane, t.lane_id)) and lane.board_id
            else None
        ),
    }

def _resolve_ticket_execution_route(
    s,
    ctx: dict,
    *,
    allow_orchestrator_override: bool = True,
) -> dict:
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.db.projects import Project
    from distr.core.orchestrator_routing import resolve_execution_route

    ticket = orm_get_by_id(s, KanbanTicket, ctx["ticket_id"]) if ctx.get("ticket_id") else None
    project = orm_get_by_id(s, Project, ctx["project_id"])
    board = None
    if ticket and ticket.lane_id:
        lane = orm_get_by_id(s, KanbanLane, ticket.lane_id)
        if lane and lane.board_id:
            board = orm_get_by_id(s, KanbanBoard, lane.board_id)
    decision = resolve_execution_route(
        project=project,
        ticket=ticket,
        board=board,
        complexity=ctx.get("complexity"),
        emit_event=False,
        allow_orchestrator_override=allow_orchestrator_override,
    )
    return decision.to_route_dict()



def register_dispatch_routes(router: APIRouter) -> None:
    @router.post("/tickets/tickets/engage-orchestrator")
    async def engage_ticket_orchestrator(body: EngageOrchestratorRequest):
        """Send a ticket to the chat orchestrator with a brief visible line and a hidden agent prompt."""
        chat_id = int(body.chat_id)
        if chat_id < 1:
            raise HTTPException(400, "chat_id is required")

        board_data: dict = {}
        local_board_id = body.local_board_id or body.board_id
        if local_board_id:
            with get_session() as s:
                board = orm_get_by_id(s, KanbanBoard, int(local_board_id))
                if board:
                    board_data = {
                        "name": board.name or "",
                        "default_project_id": board.default_project_id,
                    }
                    if board.default_project_id:
                        project = orm_get_by_id(s, Project, board.default_project_id)
                        if project:
                            board_data["default_project_name"] = project.name or ""
                            board_data["default_project_folder"] = project.folder_location or ""

        from distr.core.kanban.ticket_orchestrator_engagement import (
            activate_engagement_context,
            build_orchestrator_messages,
            emit_ticket_engagement_memory_event,
            send_ticket_engagement_to_agent,
        )

        board_data = activate_engagement_context(
            local_board_id=int(local_board_id) if local_board_id else None,
            ticket=body.ticket,
            board_data=board_data,
        )
        board_label = body.board_name or board_data.get("name") or board_data.get("activated_board_name") or ""

        project_folder = (
            body.ticket.get("linked_project_folder")
            or body.ticket.get("project_folder")
            or body.ticket.get("folder_location")
            or board_data.get("default_project_folder")
            or board_data.get("activated_project_folder")
            or ""
        )
        engage_source = (body.source or "database").strip() or "database"
        attachment_md, attachment_warn = _import_attachments_for_orchestrator_engagement(
            body.ticket,
            project_folder,
            is_local=bool(body.is_local),
            source=engage_source,
        )
        attachments_ready = bool(
            attachment_md and "_No files on this issue._" not in attachment_md
        )
        if not attachments_ready and project_folder:
            _schedule_orchestrator_attachment_followup(
                chat_id=chat_id,
                ticket=body.ticket,
                project_folder=project_folder,
                is_local=bool(body.is_local),
                source=engage_source,
                board_label=board_label,
            )

        display_message, agent_message = build_orchestrator_messages(
            body.ticket,
            is_local=bool(body.is_local),
            board_label=board_label,
            source=engage_source,
            board_data=board_data,
            attachment_markdown=attachment_md,
            attachment_warning=attachment_warn,
        )
        try:
            from distr.core.settings import load_settings_from_db, save_settings_to_db
            from distr.core.kanban.ticket_context_notes import register_ticket_chat_context

            settings = load_settings_from_db()
            settings["last_chat_id"] = chat_id
            settings["agent_current_chat_id"] = chat_id
            save_settings_to_db(settings)

            if body.is_local and body.ticket.get("id"):
                register_ticket_chat_context(chat_id, int(body.ticket["id"]))

            project_id = (
                body.ticket.get("linked_project_id")
                or board_data.get("activated_project_id")
                or board_data.get("default_project_id")
            )
            emit_ticket_engagement_memory_event(
                ticket=body.ticket,
                is_local=bool(body.is_local),
                board_id=int(local_board_id) if local_board_id else None,
                project_id=int(project_id) if project_id else None,
                display_message=display_message,
            )

            send_ticket_engagement_to_agent(
                chat_id,
                display_message,
                agent_message,
                speak=True,
                board_label=board_label,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            logger.exception("engage-orchestrator failed chat_id=%s", chat_id)
            raise HTTPException(500, "Could not send ticket to orchestrator") from exc

        return JSONResponse(
            {
                "sent": True,
                "chat_id": chat_id,
                "display_message": display_message,
            }
        )

    # ── Send ticket to project (.tickets folder) ──

    @router.post("/tickets/tickets/{ticket_id}/send-to-project")
    async def send_ticket_to_project(ticket_id: int):
        """Create a .tickets/ticket_*.md file in the linked project's folder from a Ticket Board ticket."""
        logger.info("send-to-project: request ticket_id=%s", ticket_id)
        try:
            with get_session() as s:
                return _send_ticket_to_project_impl(s, ticket_id)
        except HTTPException:
            raise
        except Exception as e:
            logger.exception("send-to-project: unhandled failure ticket_id=%s", ticket_id)
            raise HTTPException(
                500,
                "Send to project failed (see server log). "
                f"{type(e).__name__}: {e}",
            ) from e


    @router.post("/tickets/tickets/{ticket_id}/spawn-workflow")
    async def spawn_workflow_for_ticket_route(ticket_id: int, payload: SpawnWorkflowForTicketRequest, request: Request = None):
        """Create a workflow (preset or explicit steps), link ticket, optionally start run."""
        from distr.core.workflow.spawn_workflow import spawn_workflow_for_ticket

        from distr.core.kanban.lane_history import request_is_browser_ui
        if payload.start_run and request_is_browser_ui(request):
            with get_session() as s:
                ticket = s.get(KanbanTicket, ticket_id)
                if ticket is None:
                    raise HTTPException(404, "Ticket not found")
                from distr.core.work_intake.service import record_ui_ticket_request
                record_ui_ticket_request(ticket, "/tickets/tickets/{ticket_id}/spawn-workflow")
                s.commit()

        result = spawn_workflow_for_ticket(
            ticket_id,
            preset_slug=payload.preset_slug,
            steps=payload.steps,
            workflow_name=payload.workflow_name,
            workflow_input=payload.workflow_input,
            link_board_default=payload.link_board_default,
            start_run=payload.start_run,
            skip_human_checkpoints=payload.skip_human_checkpoints,
            force=payload.force,
            dispatch_async=True,
        )
        if not result.get("success"):
            raise HTTPException(400, result.get("error") or "Failed to spawn workflow")
        return JSONResponse(result)

    @router.post("/tickets/tickets/{ticket_id}/send-to-workflow")
    async def send_ticket_to_workflow(ticket_id: int, payload: SendToWorkflowRequest, request: Request = None):
        """Start the selected/default workflow for a ticket."""
        from distr.core.workflow.work_dispatch import dispatch_work_item

        with get_session() as s:
            from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
            try:
                require_plan_prerequisites(ticket_id, session=s)
            except PlanPrerequisiteError as exc:
                return JSONResponse({'success':False, 'status':'blocked', 'error':str(exc), 'detail':str(exc)}, status_code=409)
            t = orm_get_by_id(s, KanbanTicket, ticket_id)
            if not t:
                raise HTTPException(404, "Ticket not found")

            from distr.core.kanban.lane_history import request_is_browser_ui
            if request_is_browser_ui(request):
                from distr.core.work_intake.service import record_ui_ticket_request
                record_ui_ticket_request(t, "/tickets/tickets/{ticket_id}/send-to-workflow")

            lane = orm_get_by_id(s, KanbanLane, t.lane_id) if t.lane_id else None
            board = orm_get_by_id(s, KanbanBoard, lane.board_id) if lane else None
            # Keep only scalar identifiers/names to avoid detached ORM access outside session scope.
            board_id_value = (lane.board_id if lane else None)
            board_name_value = board.name if board else None

            workflow_id = payload.workflow_id or t.linked_workflow_id
            if not workflow_id:
                raise HTTPException(400, "No workflow linked to this ticket; start a workflow from the thread")

            if payload.workflow_id:
                t.linked_workflow_id = payload.workflow_id
                s.flush()

            from distr.core.project_routing import infer_ticket_project
            routing = infer_ticket_project(s, f"{t.title}\n{t.description or ''}",
                source_chat_id=t.source_chat_id,
                current_project_id=t.linked_project_id or (board.default_project_id if board else None))
            project_id_value = t.linked_project_id or routing["project_id"]
            project_name_value = None
            project_folder_value = None
            execution_route = {}
            if project_id_value:
                try:
                    project_for_route = orm_get_by_id(s, Project, int(project_id_value))
                    if project_for_route:
                        project_name_value = project_for_route.name
                        project_folder_value = project_for_route.folder_location
                except Exception:
                    logger.debug("send-to-workflow: project context resolution failed", exc_info=True)
            context = f"Ticket: {t.title}"
            workflow_brief = None
            try:
                from distr.core.kanban.ticket_workflow_brief import (
                    build_ticket_workflow_brief,
                    render_ticket_workflow_brief,
                )
                workflow_brief = build_ticket_workflow_brief(
                    s,
                    t.id,
                    board_id=board_id_value,
                    board_name=board_name_value,
                    project_id=project_id_value,
                )
                context = render_ticket_workflow_brief(workflow_brief)
            except Exception:
                logger.debug("send-to-workflow: structured brief failed", exc_info=True)
                if t.description:
                    context += f"\n\nDescription: {t.description}"

            run_metadata = {
                "source_type": "ticket_send_to_workflow",
                "project_routing": routing,
                "board_id": board_id_value,
                "board_name": board_name_value,
                "ticket_id": t.id,
                "ticket_title": t.title or "",
                "project_id": str(project_id_value) if project_id_value else None,
                "project_name": project_name_value,
                "project_folder": project_folder_value,
                "execution_route": execution_route,
                "phase": "planning",
            }
            if workflow_brief:
                run_metadata["ticket_workflow_brief"] = workflow_brief

            ticket_title_value = t.title or f"Ticket #{t.id}"
            source_chat_id_value = int(t.source_chat_id) if t.source_chat_id else None

        # The dispatch gateway opens its own sessions. Keep it outside the route
        # transaction to avoid nested SQLite locks and event-loop stalls.
        # Workflow-agent cold start can import a large optional tool set. Run it
        # outside the FastAPI event loop so the UI and progress endpoints do not
        # freeze while the ticket is being handed off.
        run_result = await asyncio.to_thread(
            dispatch_work_item,
            workflow_id=int(workflow_id),
            chat_id=source_chat_id_value,
            context=context,
            board_id=board_id_value,
            ticket_id=int(ticket_id),
            title=ticket_title_value,
            project_id=int(project_id_value) if project_id_value else None,
            source_type="ticket_send_to_workflow",
            source_ref=f"ticket:{int(ticket_id)}",
            run_metadata=run_metadata,
            dispatch_async=True,
            _session_provider=get_session,
        )
        if "error" in run_result:
            raise HTTPException(400, run_result["error"])
        # The intake route is only a starting hint. Each Development step may
        # select a scoped provider/model after preflight, so announcing this as
        # the final route produces contradictory Mission Control and TTS events.
        return JSONResponse({
            "success": True,
            "message": f"Ticket #{ticket_id} sent to workflow.",
            "project_routing": routing,
            "workflow_id": workflow_id,
            "run_id": run_result.get("run_id"),
            "chat_id": int(run_result["chat_id"]),
            "development_url": run_result["development_url"],
        })

    @router.get("/tickets/tickets/{ticket_id}/active-run")
    async def get_ticket_active_run(ticket_id: int):
        """Return the unified active execution for a ticket."""
        from distr.core.workflow.service import get_active_runs

        row = next((item for item in get_active_runs(limit=200) if item.get("ticket_id") == ticket_id), None)
        if row is None:
            return JSONResponse({"active": False})
        return JSONResponse({"active": True, "run_id": row.get("id"), **row})


    @router.get("/tickets/tickets/{ticket_id}/cli-context")
    async def get_ticket_cli_context(ticket_id: int, preview: bool = False):
        """Return the resolved project/backend context and generated CLI instruction for a ticket."""
        with get_session() as s:
            ctx = _resolve_ticket_cli_context(s, ticket_id, include_instruction=not preview)
            project = ctx["project"]
            from distr.core.project_cli_backends import get_backend_statuses, get_project_backend_id

            route = _resolve_ticket_execution_route(
                s,
                ctx,
                allow_orchestrator_override=not preview,
            )
            active_backend = route.get("backend") or get_project_backend_id(project)
            return JSONResponse({
                "ticket_id": ctx["ticket_id"],
                "title": ctx["title"],
                "project_id": ctx["project_id"],
                "project_name": ctx["project_name"],
                "project_folder": ctx["folder"],
                "complexity": ctx["complexity"],
                "instruction": ctx["instruction"],
                "backend_id": active_backend,
                "model": route.get("model") or "auto",
                "route_source": route.get("source") or "policy",
                "route_rationale": route.get("rationale") or "",
                "skills": route.get("skills") or [],
                "route": route,
                "requires_approval": bool(route.get("requires_approval")),
                "codex_reasoning_effort": route.get("codex_reasoning_effort") or "",
                "codex_service_tier": route.get("codex_service_tier") or "",
                "context_notes": (ctx.get("ticket").context_notes or "") if ctx.get("ticket") else "",
                "preview": bool(preview),
                **get_backend_statuses(active_backend),
            })

    @router.post("/tickets/tickets/{ticket_id}/send-to-cli")
    async def send_ticket_to_cli(ticket_id: int, payload: Optional[SendToCliRequest] = None, request: Request = None):
        """Send a ticket's instruction to the selected project coding backend."""

        from distr.core.orchestrator_routing import _resolved_model_provider, saved_project_execution_blocker
        from distr.core.project_cli_backends import normalize_backend_id
        from distr.core.work_intake.execution_policy import compile_requested_execution_policy
        from distr.core.work_intake.service import closed_ticket_execution_error

        payload = payload or SendToCliRequest()
        with get_session() as s:
            from distr.core.planning.prerequisites import PlanPrerequisiteError, require_plan_prerequisites
            try:
                require_plan_prerequisites(ticket_id, session=s)
            except PlanPrerequisiteError as exc:
                return JSONResponse({'success':False, 'status':'blocked', 'error':str(exc), 'detail':str(exc)}, status_code=409)
            ctx = _resolve_ticket_cli_context(s, ticket_id)
            ticket = ctx["ticket"]
            blocker = closed_ticket_execution_error(ticket, ticket.lane, ctx["board"])
            if blocker:
                return JSONResponse({"success": False, "status": "blocked", "error": blocker,
                                     "detail": blocker}, status_code=409)
            try:
                resolved_route = _resolve_ticket_execution_route(s, ctx)
            except Exception:
                logger.debug("Could not resolve ticket route before dispatch", exc_info=True)
                detail = "Decisions could not resolve a project execution route."
                return JSONResponse({"success": False, "status": "blocked", "error": detail,
                                     "detail": detail}, status_code=503)
            route_backend = str(resolved_route.get("backend") or "").strip()
            backend_for_run = (payload.backend_id or "").strip() or route_backend
            selected_backend = normalize_backend_id(backend_for_run)
            switched_backend = selected_backend != normalize_backend_id(route_backend)
            if switched_backend:
                resolved_route = {
                    **resolved_route,
                    "backend": selected_backend,
                    "model": "auto",
                    "model_provider": _resolved_model_provider(selected_backend, {}),
                    "codex_reasoning_effort": "",
                    "codex_service_tier": "",
                }
            requested_model = (payload.model or "").strip()
            requested_provider = (payload.model_provider or "").strip().lower()
            if requested_provider:
                if selected_backend != "pi":
                    raise HTTPException(422, "An explicit model provider is supported only by the Pi backend.")
                if requested_model.lower() in {"", "auto", "default"}:
                    raise HTTPException(422, "An explicit model provider requires an exact model.")
            model_for_run = requested_model or str(resolved_route.get("model") or "").strip()
            model_provider = requested_provider or str(resolved_route.get("model_provider") or "")
            blocker = saved_project_execution_blocker(model_provider, model_for_run)
            if blocker:
                return JSONResponse({"success": False, "status": "blocked", "error": blocker,
                                     "detail": blocker}, status_code=409)
            from distr.core.kanban.lane_history import request_is_browser_ui
            board_user_request = request_is_browser_ui(request)
            if board_user_request:
                from distr.core.work_intake.service import record_ui_ticket_request
                record_ui_ticket_request(ctx["ticket"], "/tickets/tickets/{ticket_id}/send-to-cli")
                s.commit()
            title = ctx["title"]
            tid = ctx["ticket_id"]
            project_id = ctx["project_id"]
            project_name = ctx["project_name"]
            complexity = ctx["complexity"]
            board = ctx.get("board")
            board_id = int(board.id) if board and getattr(board, "id", None) else None
            ticket = ctx.get("ticket")
            linked_wf = getattr(ticket, "linked_workflow_id", None) if ticket else None
            instruction_override = (payload.instruction or "").strip()
            instruction = instruction_override or ctx["instruction"]
            request_policy = compile_requested_execution_policy(instruction_override or ctx["description"])

        from distr.core.project_cli_backends.ide_handoff import is_ide_backend

        ide_mode = is_ide_backend(backend_for_run)

        # Create audit trail + dispatch run (bridge URLs for IDE plugin callbacks)
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep
        from distr.core.kanban.project_watchdog import shared_ticket_capacity_error
        from distr.core.kanban.ticket_cli_memory import (
            close_unstarted_ticket_cli_dispatch,
            create_ticket_cli_dispatch_run,
            enrich_kanban_ticket_cli_instruction,
        )

        audit_id = step_id = run_id = None
        try:
            with get_session() as s:
                connection = s.connection()
                if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                capacity_error = shared_ticket_capacity_error(s, tid)
                if capacity_error:
                    return JSONResponse({
                        "success": False, "status": "blocked", "reason_code": "ticket_capacity",
                        "error": capacity_error, "detail": capacity_error,
                    }, status_code=409)
                audit = AutoWorkflow(
                    name=f"{project_name} · {title}",
                    status="in_progress",
                    workflow_type="project_cli",
                )
                s.add(audit)
                s.flush()
                step = AutoWorkflowStep(
                    workflow_id=audit.id,
                    position=0,
                    name=title[:120],
                    instruction=instruction[:500],
                    status="waiting" if ide_mode else "running",
                    tool_used="project_cli",
                )
                s.add(step)
                s.flush()
                run_id = create_ticket_cli_dispatch_run(
                    s,
                    audit_workflow_id=int(audit.id),
                    step_id=int(step.id),
                    ticket_id=int(tid),
                    project_id=int(project_id),
                    board_id=board_id,
                    ide_mode=ide_mode,
                    backend_id=backend_for_run or "cursor",
                    board_user_request=board_user_request,
                )
                instruction = enrich_kanban_ticket_cli_instruction(
                    s,
                    ticket_id=int(tid),
                    project_id=int(project_id),
                    board_id=board_id,
                    base_instruction=instruction,
                    run_id=run_id,
                    linked_workflow_id=int(linked_wf) if linked_wf else None,
                )
                step.instruction = instruction[:500]
                created_audit_id, created_step_id = int(audit.id), int(step.id)
                s.commit()
                audit_id, step_id = created_audit_id, created_step_id
        except Exception:
            run_id = None
            logger.debug("send_ticket_to_cli: dispatch run setup failed", exc_info=True)
            try:
                from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                hook_ensure_workspace("tickets", tid, reason="send_to_cli")
                if linked_wf:
                    hook_ensure_workspace("workflows", int(linked_wf), reason="send_to_cli")
                hook_ensure_workspace("projects", project_id, reason="send_to_cli")
            except Exception:
                pass

        from distr.core.db.projects import Project
        from distr.core.kanban.canonical_launch import has_canonical_contract
        from distr.core.kanban.validation import CanonicalPacketConflict, ValidationBlocked
        from distr.core.project_cli_backends.registry import get_project_backend_id, run_project_task

        def close_unstarted_dispatch(status: str, reason: str) -> None:
            if run_id is None:
                return
            try:
                with get_session() as s:
                    closed = close_unstarted_ticket_cli_dispatch(s, run_id, status=status, reason=reason)
                    if closed:
                        s.commit()
                if closed:
                    from distr.gui.web.workflow_events import increment_workflow_updated

                    increment_workflow_updated()
            except Exception:
                logger.exception("Could not close unstarted ticket dispatch %s", run_id)

        try:
            with get_session() as s:
                project = orm_get_by_id(s, Project, project_id)
                if not project:
                    raise HTTPException(400, "Project no longer exists")
                ctx = _resolve_ticket_cli_context(s, ticket_id, include_instruction=False)
                route = resolved_route
                canonical_ticket = has_canonical_contract(ctx["ticket"])
                default_backend = get_project_backend_id(project)
            backend_override = (payload.backend_id or "").strip() or route.get("backend")
            model_override = model_for_run
            if not switched_backend and model_for_run.lower() in ("", "auto"):
                model_override = None
            codex_reasoning_effort = (
                (payload.codex_reasoning_effort or "").strip()
                or route.get("codex_reasoning_effort")
                or None
            )
            codex_service_tier = (
                (payload.codex_service_tier or "").strip()
                or route.get("codex_service_tier")
                or None
            )
            waits_for_worker = canonical_ticket and not is_ide_backend(backend_override or default_backend)
            from distr.core.kanban.lifecycle import move_ticket_to_delivery_lane

            if not waits_for_worker:
                with get_session() as s:
                    move_ticket_to_delivery_lane(s, tid, "In Progress")
                    s.commit()
            # The ticket's Development thread owns this run: the run carries its chat id and the
            # thread timer counts it, pausing (with a time entry) when the run ends.
            from distr.core.kanban.ticket_work_thread import (
                ensure_ticket_work_thread,
                finish_ticket_run_time,
                start_ticket_run_time,
            )

            thread_id = ensure_ticket_work_thread(tid)
            if thread_id and not waits_for_worker:
                start_ticket_run_time(thread_id)
            try:
                with get_session() as s:
                    project = orm_get_by_id(s, Project, project_id)
                    if not project:
                        raise HTTPException(400, "Project no longer exists")
                    result = await run_project_task(
                        project,
                        instruction,
                        chat_id=int(thread_id) if thread_id else None,
                        audit_id=audit_id,
                        workflow_id=audit_id,
                        run_id=run_id,
                        step_id=step_id,
                        ticket_id=tid,
                        ticket_complexity=complexity,
                        origin="kanban_ticket",
                        backend_id_override=backend_override,
                        model_override=model_override,
                        codex_reasoning_effort_override=codex_reasoning_effort,
                        codex_service_tier_override=codex_service_tier,
                        adapter_options={
                            "model_provider": model_provider,
                            "required_capabilities": ["code", "files"],
                            "task_intent": (route.get("task_profile") or {}).get("intent") or "implementation",
                            "skills": list(route.get("skills") or []),
                            **({"read_only_expected": True} if request_policy.get("read_only") else {}),
                        },
                    )
            finally:
                if thread_id and not waits_for_worker:
                    finish_ticket_run_time(thread_id)
            if result.success and not result.waits_for_human:
                try:
                    with get_session() as s:
                        current_ticket = orm_get_by_id(s, KanbanTicket, tid)
                        if current_ticket and current_ticket.lane and current_ticket.lane.name != "QA":
                            move_ticket_to_delivery_lane(s, tid, "QA", raise_on_validation_failure=True)
                            s.commit()
                except ValidationBlocked as exc:
                    detail = f"Ticket #{tid} finished execution. QA is blocked. {exc}"
                    return JSONResponse({
                        "success": False,
                        "execution_success": True,
                        "status": "blocked",
                        "message": detail,
                        "error": detail,
                        "detail": detail,
                        "audit_id": audit_id,
                        "run_id": run_id,
                        "execution_session_id": result.execution_session_id,
                        "backend_id": result.backend_id,
                        "engine": result.engine,
                    }, status_code=409)
                except ValueError:
                    # Do not turn a successful worker result into an HTTP 500
                    # if a human moved the card while it was running.
                    logger.info("Ticket %s changed lanes during direct CLI execution", tid)
        except CanonicalPacketConflict as exc:
            close_unstarted_dispatch("blocked", str(exc))
            return JSONResponse({
                "success": False, "status": "blocked", "message": str(exc), "error": str(exc), "detail": str(exc),
                "audit_id": audit_id, "run_id": run_id,
            }, status_code=409)
        except Exception as e:
            logger.error(f"Failed to send ticket to project backend: {e}")
            close_unstarted_dispatch("failed", str(e))
            return JSONResponse({
                "success": False, "status": "failed", "message": str(e), "error": str(e),
                "audit_id": audit_id, "run_id": run_id,
            }, status_code=500)

        error = result.error
        if result.waits_for_human:
            status = "needs_input"
            message = result.error or (
                f"Ticket #{tid} is waiting for the backend handoff to finish."
                if result.success else result.output or f"Ticket #{tid} needs input before it can proceed."
            )
            if not result.success:
                error = message
        elif result.success:
            status = "completed"
            message = f"Ticket #{tid} ran on the project backend for '{project_name}'. Check the execution trail for its result."
        else:
            status = "failed"
            message = error = result.error or f"Ticket #{tid} failed on the project backend. Check its execution trail."

        if not result.success and not result.execution_session_id:
            close_unstarted_dispatch("cancelled" if result.waits_for_human else "failed", message)

        return JSONResponse({
            "success": result.success,
            "status": status,
            "message": message,
            "audit_id": audit_id,
            "run_id": run_id,
            "execution_session_id": result.execution_session_id,
            "backend_id": result.backend_id,
            "engine": result.engine,
            "error": error,
        })

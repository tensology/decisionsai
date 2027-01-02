"""Board CRUD, activation scope, notes, sidebar documents, and learned rules routes."""
from fastapi import APIRouter, HTTPException, File, UploadFile, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, or_
from sqlalchemy.orm import selectinload
from datetime import datetime, timezone
import shutil
import asyncio
import secrets
from pathlib import Path

from distr.core.paths import DB_DIR
from distr.gui.web.pagination import clamp_limit, clamp_offset
from distr.core.kanban.ticket_policy import (
    infer_ticket_complexity,
    normalize_source_provider,
    normalize_ticket_complexity,
    resolve_ticket_complexity,
)
from distr.core.kanban.lifecycle import ensure_delivery_lanes, ensure_project_boards
from distr.core.db.orm_compat import orm_get_by_id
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
    BoardCreate,
    BoardUpdate,
    KanbanDocumentCreate,
    KanbanDocumentUpdate,
    ProjectNotesUpdate,
    _load_kanban_sidebar_documents,
    _save_kanban_sidebar_documents,
)
from distr.gui.web.routes.kanban.external_sync import (
    _project_context_payload,
    _ticket_source_payload,
    _workflow_board_ticket_payload,
)


def register_board_routes(router: APIRouter) -> None:
    @router.post("/tickets/boards/{board_id}/use")
    async def set_board_in_use(board_id: int):
        """Set this board (and its linked project) as the active scope.

        A board and its project are one scope decision. Leaving an old project
        active made the next implicit work request target the wrong project,
        because work intake resolves scope from the active project. Activating
        a board now activates its linked project in the same transaction.
        """
        with get_session() as s:
            from distr.core.kanban.scope import set_active_board

            board = orm_get_by_id(s, KanbanBoard, board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            # One scope: activating the board also activates its project.
            project, _board = set_active_board(s, board_id)
            linked_project = (
                {"id": project.id, "name": project.name} if project is not None else None
            )

            return JSONResponse({
                "success": True,
                # Already activated server-side; clients must not prompt again.
                "project_activated": bool(linked_project),
                "linked_project": linked_project,
            })

    # ── Boards ──

    @router.get("/tickets/boards")
    async def list_boards(include_archived: bool = False):
        with get_session() as s:
            ensure_project_boards(s)
            from distr.core.kanban.scope import reconcile_active_scope

            # A project and its board are one scope; heal any legacy drift so
            # the sidebar, the Projects page and work intake agree.
            reconcile_active_scope(s)
            query = s.query(KanbanBoard)
            if not include_archived:
                query = query.filter((KanbanBoard.archived == False) | (KanbanBoard.archived == None))
            boards = query.order_by(KanbanBoard.position, KanbanBoard.name).all()
            project_ids = {int(b.default_project_id) for b in boards if b.default_project_id}
            projects = {
                p.id: p
                for p in s.query(Project).filter(Project.id.in_(project_ids)).all()
            } if project_ids else {}
            result = []
            for b in boards:
                default_project = projects.get(b.default_project_id)
                result.append({
                    "id": b.id, "name": b.name, "description": b.description or "",
                    "source": b.source, "external_board_id": b.external_board_id,
                    "external_url": b.external_url, "color": b.color or "",
                    "position": b.position or 0,
                    "archived": getattr(b, 'archived', False) or False,
                    "in_use": getattr(b, 'in_use', False) or False,
                    "board_type": getattr(b, 'board_type', None) or "website",
                    "default_project_id": b.default_project_id,
                    **_project_context_payload(default_project, "default"),
                    "folder_location": default_project.folder_location if default_project else "",
                    "startup_instructions": default_project.startup_instructions if default_project else "",
                    "notes": (default_project.notes or "") if default_project else "",
                    "start_time_tracker": bool(default_project.start_time_tracker) if default_project else True,
                    "default_workflow_id": b.default_workflow_id,
                })
            return JSONResponse(result)

    @router.post("/tickets/boards")
    async def create_board(payload: BoardCreate):
        from distr.core.db.kanban import VIDEO_PRODUCTION_LANES, normalize_board_type

        with get_session() as s:
            resolved_type = normalize_board_type(payload.board_type)
            board = KanbanBoard(
                name=payload.name,
                description=payload.description or "",
                source="database",
                board_type=resolved_type,
            )
            s.add(board)
            s.flush()
            project = Project(
                name=payload.name,
                description=payload.description or "",
                folder_location=str(payload.folder_location or "").strip() or None,
                startup_instructions=payload.startup_instructions or "",
                notes=payload.notes or "",
                start_time_tracker=bool(payload.start_time_tracker),
                kanban_board_id=int(board.id),
            )
            s.add(project)
            s.flush()
            board.default_project_id = int(project.id)
            if resolved_type == "video_production":
                for idx, lane_name in enumerate(VIDEO_PRODUCTION_LANES):
                    s.add(KanbanLane(board_id=board.id, name=lane_name, position=idx))
            else:
                ensure_delivery_lanes(s, board.id)
            s.flush()
            try:
                from distr.core.workspace_memory.provision import bootstrap_board

                bootstrap_board(board.id)
            except Exception:
                pass
            return JSONResponse(
                {
                    "success": True,
                    "id": board.id,
                    "project_id": project.id,
                    "board_type": resolved_type,
                }
            )

    # Project Notes (projects.notes): one editable markdown note per project. Development and
    # proposal runs for the project include it in their instruction (see project_notes_block).
    @router.get("/projects/{project_id}/notes")
    async def get_project_notes(project_id: int):
        with get_session() as s:
            project = s.get(Project, int(project_id))
            if project is None or project.deleted_at is not None:
                raise HTTPException(404, "Project not found")
            return JSONResponse({"project_id": int(project.id), "notes": project.notes or ""})

    @router.put("/projects/{project_id}/notes")
    async def update_project_notes(project_id: int, payload: ProjectNotesUpdate):
        with get_session() as s:
            project = s.get(Project, int(project_id))
            if project is None or project.deleted_at is not None:
                raise HTTPException(404, "Project not found")
            project.notes = payload.notes
            project.modified_date = datetime.utcnow()
            s.commit()
            return JSONResponse({"success": True, "project_id": int(project_id), "notes": payload.notes})

    @router.put("/tickets/boards/{board_id}")
    async def update_board(board_id: int, payload: BoardUpdate):
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard,board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            target_project_id = payload.default_project_id if payload.default_project_id is not None else board.default_project_id
            if target_project_id:
                target_project = s.get(Project, int(target_project_id))
                if target_project is None or target_project.deleted_at is not None:
                    raise HTTPException(409, "Project is not available for active work")
            previous_default_project_id = board.default_project_id
            if payload.name is not None:
                board.name = payload.name
            if payload.description is not None:
                board.description = payload.description
            if payload.default_workflow_id is not None:
                board.default_workflow_id = payload.default_workflow_id if payload.default_workflow_id else None
            if payload.default_project_id is not None:
                board.default_project_id = payload.default_project_id if payload.default_project_id else None
            if payload.default_snippet_id is not None:
                board.default_snippet_id = payload.default_snippet_id if payload.default_snippet_id else None
            if payload.default_action_id is not None:
                board.default_action_id = payload.default_action_id if payload.default_action_id else None
            if payload.color is not None:
                board.color = payload.color if payload.color else None
            if payload.position is not None:
                board.position = payload.position
            if payload.board_type is not None:
                from distr.core.db.kanban import VIDEO_PRODUCTION_LANES, normalize_board_type

                new_type = normalize_board_type(payload.board_type)
                old_type = normalize_board_type(getattr(board, "board_type", None))
                board.board_type = new_type
                if new_type != old_type:
                    ticket_count = (
                        s.query(KanbanTicket)
                        .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                        .filter(KanbanLane.board_id == int(board.id))
                        .count()
                    )
                    if ticket_count == 0:
                        target_names = (
                            list(VIDEO_PRODUCTION_LANES)
                            if new_type == "video_production"
                            else ["Backlog", "In Progress", "QA", "Complete"]
                        )
                        existing_lanes = (
                            s.query(KanbanLane)
                            .filter(KanbanLane.board_id == int(board.id))
                            .order_by(KanbanLane.position, KanbanLane.id)
                            .all()
                        )
                        for idx, lname in enumerate(target_names):
                            if idx < len(existing_lanes):
                                existing_lanes[idx].name = lname
                                existing_lanes[idx].position = idx
                            else:
                                s.add(KanbanLane(board_id=int(board.id), name=lname, position=idx))
                        for extra in existing_lanes[len(target_names):]:
                            s.delete(extra)
            if payload.orchestrator_policy is not None:
                import json as _json
                board.orchestrator_policy = _json.dumps(payload.orchestrator_policy or {})
            project_fields_changed = any(
                value is not None
                for value in (payload.folder_location, payload.startup_instructions, payload.notes, payload.start_time_tracker)
            )
            project = s.get(Project, int(board.default_project_id)) if board.default_project_id else None
            if project is None and project_fields_changed:
                project = Project(name=board.name, kanban_board_id=int(board.id))
                s.add(project)
                s.flush()
                board.default_project_id = int(project.id)
            if project is not None:
                if payload.name is not None:
                    project.name = payload.name
                if payload.description is not None:
                    project.description = payload.description
                if payload.folder_location is not None:
                    project.folder_location = str(payload.folder_location or "").strip() or None
                if payload.startup_instructions is not None:
                    project.startup_instructions = payload.startup_instructions
                if payload.notes is not None:
                    project.notes = payload.notes
                if payload.start_time_tracker is not None:
                    project.start_time_tracker = bool(payload.start_time_tracker)
                project.kanban_board_id = int(board.id)
            s.commit()
            
            # Sync Project's kanban_board_id reference if default_project_id changed
            if payload.default_project_id is not None:
                if (
                    previous_default_project_id
                    and previous_default_project_id != board.default_project_id
                ):
                    previous = s.query(Project).filter(Project.id == previous_default_project_id).first()
                    if previous and previous.kanban_board_id == board.id:
                        previous.kanban_board_id = None
                if board.default_project_id:
                    proj = s.query(Project).filter(Project.id == board.default_project_id).first()
                    if proj and proj.kanban_board_id != board.id:
                        proj.kanban_board_id = board.id
                s.commit()
            try:
                from distr.core.workspace_memory.lifecycle import hook_ensure_workspace
                from distr.core.workspace_memory.sync import sync_projection_for_project

                hook_ensure_workspace("boards", board_id, reason="update_board")
                affected_project_ids = {
                    int(project_id)
                    for project_id in (previous_default_project_id, board.default_project_id)
                    if project_id
                }
                for project_id in affected_project_ids:
                    hook_ensure_workspace("projects", project_id, force=True, reason="update_board")
                    sync_projection_for_project(project_id, force=True)
            except Exception:
                logger.debug("update_board: workspace sync failed", exc_info=True)
            return JSONResponse({"success": True, "board_type": board.board_type or "website"})

    @router.delete("/tickets/boards/{board_id}")
    async def delete_board(board_id: int, delete_repository: bool = False):
        repository_path = ""
        linked_files: list[str] = []
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard,board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            project = s.get(Project, int(board.default_project_id)) if board.default_project_id else None
            if project is not None:
                if delete_repository:
                    raise HTTPException(400, "Project removal preserves repository files")
                from distr.core.tensology_project_removals import remove_project, RemovalBlocked
                from distr.core.tensology_project_sync import invalidate_project_sync
                try:
                    remove_project(s, project.id)
                    s.commit()
                except RemovalBlocked as exc:
                    raise HTTPException(409, str(exc))
                invalidate_project_sync()
                return JSONResponse({"success": True, "repository_path": project.folder_location or "", "repository_deleted": False})
            repository_path = ""
            if delete_repository and repository_path:
                target = Path(repository_path).expanduser().resolve()
                home = Path.home().resolve()
                if target == home or target == Path(target.anchor) or len(target.parts) < 4:
                    raise HTTPException(400, "Refusing to delete a broad repository path")
            tickets = [ticket for lane in board.lanes for ticket in lane.tickets]
            chat_ids = {int(ticket.source_chat_id) for ticket in tickets if ticket.source_chat_id}
            from distr.core.db.automation import Automation
            from distr.core.db.workflow import DevelopmentWorkItem, PlanItem, PlanItemRevision, PlanWorkspace

            board_source = str(board.source or "database").strip().lower()
            board_key = (
                f"{board_source}:{str(board.external_board_id).strip()}"
                if board_source in {"jira", "trello"} and str(board.external_board_id or "").strip()
                else f"decisions:{int(board.id)}"
            )
            board_thread_ids = {
                int(row.chat_id)
                for row in s.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.board_key == board_key).all()
            }
            automation_rows = s.query(Automation).filter(Automation.board_id == int(board.id)).all()
            automation_thread_ids = {int(row.thread_chat_id) for row in automation_rows if row.thread_chat_id}
            chat_ids.update(board_thread_ids)
            chat_ids.update(automation_thread_ids)
            # Board cascades only remove Development threads, never agent conversations.
            from distr.core.db import Chat as _Chat
            from distr.core.workflow.development_threads import is_development_thread

            chat_ids = {
                cid for cid in chat_ids
                if (row := s.get(_Chat, cid)) is not None
                and row.parent_id is None
                and is_development_thread(s, row)
            }
            linked_files = [str(file.file_path or "") for ticket in tickets for file in ticket.files if file.file_path]
            if chat_ids:
                from distr.core.db import Chat
                from distr.core.db.workflow import AutoWorkflowRun, DevelopmentCommand, DevelopmentPlanRevision, StudioArtifact

                s.query(AutoWorkflowRun).filter(AutoWorkflowRun.chat_id.in_(chat_ids)).delete(synchronize_session=False)
                s.query(DevelopmentCommand).filter(DevelopmentCommand.chat_id.in_(chat_ids)).delete(synchronize_session=False)
                s.query(DevelopmentPlanRevision).filter(DevelopmentPlanRevision.chat_id.in_(chat_ids)).delete(synchronize_session=False)
                s.query(StudioArtifact).filter(StudioArtifact.chat_id.in_(chat_ids)).delete(synchronize_session=False)
                s.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.chat_id.in_(chat_ids)).delete(synchronize_session=False)
                s.query(Chat).filter(Chat.parent_id.in_(chat_ids)).delete(synchronize_session=False)
                s.query(Chat).filter(Chat.id.in_(chat_ids)).delete(synchronize_session=False)
            for automation in automation_rows:
                s.delete(automation)
            workspaces = s.query(PlanWorkspace).filter(PlanWorkspace.board_key == board_key).all()
            for workspace in workspaces:
                item_ids = [int(item.id) for item in s.query(PlanItem).filter(PlanItem.workspace_id == workspace.id).all()]
                if item_ids:
                    s.query(PlanItemRevision).filter(PlanItemRevision.item_id.in_(item_ids)).delete(synchronize_session=False)
                    s.query(PlanItem).filter(PlanItem.id.in_(item_ids)).delete(synchronize_session=False)
                s.delete(workspace)
            s.delete(board)
            s.commit()
        managed_roots = [
            Path(DB_DIR).expanduser().resolve(),
            (Path.home() / ".decisions" / "work").resolve(),
        ]
        if repository_path:
            managed_roots.append((Path(repository_path).expanduser().resolve() / ".decisions" / "intake").resolve())
        for raw_path in linked_files:
            candidate = Path(raw_path).expanduser().resolve()
            if any(root == candidate or root in candidate.parents for root in managed_roots):
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove linked board file %s", candidate)
        repository_deleted = False
        if delete_repository and repository_path:
            target = Path(repository_path).expanduser().resolve()
            if target.is_dir():
                shutil.rmtree(target)
                repository_deleted = True
        from distr.core.workspace_memory.lifecycle import hook_remove_workspace

        hook_remove_workspace("boards", board_id)
        return JSONResponse({"success": True, "repository_path": repository_path, "repository_deleted": repository_deleted})

    @router.post("/tickets/boards/{board_id}/archive")
    async def archive_board(board_id: int):
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard,board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            board.archived = True
            return JSONResponse({"success": True})

    @router.post("/tickets/boards/{board_id}/unarchive")
    async def unarchive_board(board_id: int):
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard,board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            board.archived = False
            return JSONResponse({"success": True})

    @router.post("/tickets/boards/reorder")
    async def reorder_boards(payload: dict):
        """Reorder boards. Expects {"order": [id1, id2, ...]}"""
        order = payload.get("order", [])
        if not order:
            return JSONResponse({"success": True})
        with get_session() as s:
            for pos, board_id in enumerate(order):
                board = orm_get_by_id(s, KanbanBoard,board_id)
                if board:
                    board.position = pos
            return JSONResponse({"success": True})

    @router.get("/tickets/documents")
    async def list_kanban_documents():
        return JSONResponse(_load_kanban_sidebar_documents())

    @router.post("/tickets/documents")
    async def create_kanban_document(payload: KanbanDocumentCreate):
        docs = _load_kanban_sidebar_documents()
        doc_id = secrets.token_hex(8)
        title = (payload.title or "Untitled").strip() or "Untitled"
        doc = {
            "id": doc_id,
            "title": title,
            "content": payload.content or "",
            "modified_at": datetime.utcnow().isoformat() + "Z",
        }
        docs.append(doc)
        _save_kanban_sidebar_documents(docs)
        return JSONResponse(doc)

    @router.put("/tickets/documents/{doc_id}")
    async def update_kanban_document(doc_id: str, payload: KanbanDocumentUpdate):
        docs = _load_kanban_sidebar_documents()
        idx = next((i for i, d in enumerate(docs) if d.get("id") == doc_id), None)
        if idx is None:
            raise HTTPException(404, "Note not found")
        doc = docs[idx]
        if payload.title is not None:
            doc["title"] = payload.title.strip() or "Untitled"
        if payload.content is not None:
            doc["content"] = payload.content
        doc["modified_at"] = datetime.utcnow().isoformat() + "Z"
        docs[idx] = doc
        _save_kanban_sidebar_documents(docs)
        return JSONResponse(doc)

    @router.delete("/tickets/documents/{doc_id}")
    async def delete_kanban_document(doc_id: str):
        docs = _load_kanban_sidebar_documents()
        next_docs = [d for d in docs if d.get("id") != doc_id]
        if len(next_docs) == len(docs):
            raise HTTPException(404, "Note not found")
        _save_kanban_sidebar_documents(next_docs)
        return JSONResponse({"success": True})

    @router.get("/tickets/boards/{board_id}")
    async def get_board(board_id: int, include_archived: bool = False):
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard,board_id)
            if not board:
                raise HTTPException(404, "Board not found")
            # Get WhatsApp links for this board
            from distr.core.db import WhatsAppPhoneLink
            from distr.core.orchestrator import parse_board_orchestrator_policy
            whatsapp_links = s.query(WhatsAppPhoneLink).filter_by(board_id=board_id).all()
            project_ids = {int(board.default_project_id)} if board.default_project_id else set()
            for lane in board.lanes:
                for t in lane.tickets:
                    if t.linked_project_id:
                        project_ids.add(int(t.linked_project_id))
            projects = {
                p.id: p
                for p in s.query(Project).filter(Project.id.in_(project_ids)).all()
            } if project_ids else {}
            default_project = projects.get(board.default_project_id)
            lanes = []
            from distr.core.kanban.ticket_merge import is_merged_duplicate
            from distr.core.db.workflow import AutoWorkflowRun

            ticket_ids = [ticket.id for lane in board.lanes for ticket in lane.tickets]
            waiting_approvals = set()
            interrupted_runs = set()
            if ticket_ids:
                latest = s.query(func.max(AutoWorkflowRun.id)).join(
                    KanbanTicket, KanbanTicket.id == AutoWorkflowRun.ticket_id,
                ).filter(
                    AutoWorkflowRun.ticket_id.in_(ticket_ids),
                    or_(KanbanTicket.created_date.is_(None), AutoWorkflowRun.started_at >= KanbanTicket.created_date),
                ).group_by(AutoWorkflowRun.ticket_id)
                payload = AutoWorkflowRun.run_data
                valid_data = func.iif(func.json_valid(payload), payload, "{}")
                waiting_runs = s.query(
                    AutoWorkflowRun.ticket_id,
                    AutoWorkflowRun.status,
                    AutoWorkflowRun.run_data,
                    func.json_extract(valid_data, "$.waiting_kind"),
                    func.json_extract(valid_data, "$.incomplete_report.state"),
                ).filter(
                    AutoWorkflowRun.id.in_(latest),
                    AutoWorkflowRun.status.in_(["waiting", "running"]),
                    or_(AutoWorkflowRun.board_id == board_id, AutoWorkflowRun.board_id.is_(None)),
                ).all()
                from distr.core.workflow.checkpoint_gate import checkpoint_gate_awaiting_approval, parse_run_data

                waiting_approvals = set()
                interrupted_candidates = []
                for ticket_id, run_status, raw_data, kind, incomplete_state in waiting_runs:
                    data = parse_run_data(raw_data)
                    gate_waiting = checkpoint_gate_awaiting_approval(run_status, data)
                    if (str(run_status or "").lower() == "waiting" or gate_waiting) and (
                        kind in {"run_briefing", "step_review"} or gate_waiting
                    ):
                        waiting_approvals.add(ticket_id)
                    interrupted_candidates.append((ticket_id, kind, incomplete_state, run_status, gate_waiting))
                waiting_runs = [
                    (ticket_id, kind, state)
                    for ticket_id, kind, state, run_status, gate_waiting in interrupted_candidates
                    if str(run_status or "").lower() == "waiting" or gate_waiting
                ]
                interrupted_runs = {
                    ticket_id for ticket_id, kind, state in waiting_runs
                    if kind == "restart_recovery" and state == "interrupted"
                }
            for lane in board.lanes:
                tickets = []
                for t in lane.tickets:
                    archived = is_merged_duplicate(t)
                    if archived and not include_archived:
                        continue
                    linked_project = projects.get(t.linked_project_id)
                    payload = {
                        "id": t.id, "title": t.title, "description": t.description or "",
                        "priority": t.priority or "medium", "position": t.position,
                        "complexity": normalize_ticket_complexity(t.complexity),
                        "time_estimate": t.time_estimate or "",
                        "time_spent": t.time_spent or "",
                        "context_notes": t.context_notes or "",
                        "external_source": t.external_source, "external_id": t.external_id,
                        "external_url": t.external_url,
                        "linked_workflow_id": t.linked_workflow_id,
                        "workflow_queue_position": t.workflow_queue_position or 0,
                        "linked_project_id": t.linked_project_id,
                        **_project_context_payload(linked_project, "linked"),
                        # Keep the stored queue marker for the worker-start transition.
                        "workflow_status": "waiting" if t.id in waiting_approvals else t.workflow_status,
                        "workflow_interrupted": t.id in interrupted_runs,
                        "linked_snippet_id": t.linked_snippet_id,
                        "linked_action_id": t.linked_action_id,
                        "files": [_ticket_file_payload(t.id, f) for f in t.files],
                        "links": [{"id": l.id, "title": l.title, "url": l.url} for l in t.links],
                        "todos": [{"id": td.id, "text": td.text, "done": td.done, "position": td.position} for td in t.todos],
                        "whatsapp_message_id": t.whatsapp_message_id,
                        "whatsapp_message_wa_id": t.whatsapp_message_wa_id,
                        "source_chat_id": t.source_chat_id,
                        **_ticket_source_payload(t),
                    }
                    if archived:
                        payload["archived"] = True
                        payload["merged_into_ticket_id"] = t.merged_into_ticket_id
                    tickets.append(payload)
                lanes.append({"id": lane.id, "name": lane.name, "position": lane.position, "tickets": tickets})
            return JSONResponse({
                "id": board.id, "name": board.name, "description": board.description or "",
                "source": board.source, "external_board_id": board.external_board_id,
                "external_url": board.external_url, "lanes": lanes,
                "default_workflow_id": board.default_workflow_id,
                "default_project_id": board.default_project_id,
                **_project_context_payload(default_project, "default"),
                "default_snippet_id": board.default_snippet_id,
                "default_action_id": board.default_action_id,
                "color": board.color or "",
                "board_type": getattr(board, "board_type", None) or "website",
                "in_use": getattr(board, 'in_use', False) or False,
                "orchestrator_policy": parse_board_orchestrator_policy(getattr(board, "orchestrator_policy", None)),
                "whatsapp_links": [{"id": l.id, "phone_number": l.phone_number, "contact_name": l.contact_name, "auto_snapshot": l.auto_snapshot or False} for l in whatsapp_links],
            })

    @router.get("/tickets/boards/{board_id}/workflow-view")
    async def get_board_workflow_view(board_id: int):
        """Lightweight board payload for the workflows ticket sidebar."""
        def _load_payload():
            with get_session() as s:
                board = (
                    s.query(KanbanBoard)
                    .options(
                        selectinload(KanbanBoard.lanes).selectinload(KanbanLane.tickets),
                    )
                    .filter(KanbanBoard.id == board_id)
                    .first()
                )
                if not board:
                    raise HTTPException(404, "Board not found")

                project_ids = {int(board.default_project_id)} if board.default_project_id else set()
                for lane in board.lanes:
                    for ticket in lane.tickets:
                        if ticket.linked_project_id:
                            project_ids.add(int(ticket.linked_project_id))
                projects = {
                    p.id: p
                    for p in s.query(Project).filter(Project.id.in_(project_ids)).all()
                } if project_ids else {}
                default_project = projects.get(board.default_project_id)
                lanes = []
                for lane in board.lanes:
                    from distr.core.kanban.ticket_merge import is_merged_duplicate
                    tickets = [
                        _workflow_board_ticket_payload(
                            ticket,
                            linked_project=projects.get(ticket.linked_project_id),
                        )
                        for ticket in lane.tickets
                        if not is_merged_duplicate(ticket)
                    ]
                    lanes.append({
                        "id": lane.id,
                        "name": lane.name,
                        "position": lane.position,
                        "tickets": tickets,
                    })
                return {
                    "id": board.id,
                    "name": board.name,
                    "description": board.description or "",
                    "source": board.source,
                    "external_board_id": board.external_board_id,
                    "external_url": board.external_url,
                    "lanes": lanes,
                    "default_workflow_id": board.default_workflow_id,
                    "default_project_id": board.default_project_id,
                    **_project_context_payload(default_project, "default"),
                    "color": board.color or "",
                    "in_use": getattr(board, "in_use", False) or False,
                }

        return JSONResponse(await asyncio.to_thread(_load_payload))

    @router.get("/tickets/boards/{board_id}/activity")
    async def board_activity(board_id: int, event_limit: int = 50, rule_limit: int = 20):
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard, board_id)
            if not board:
                raise HTTPException(404, "Board not found")
        try:
            from distr.core.orchestrator import list_board_activity

            return JSONResponse(list_board_activity(board_id, event_limit=clamp_limit(event_limit, default=50), rule_limit=clamp_limit(rule_limit, default=20)))
        except Exception as e:
            logger.error("Board activity failed: %s", e, exc_info=True)
            raise HTTPException(500, str(e))

    @router.patch("/tickets/boards/{board_id}/orchestrator-learned-rules/{rule_id}")
    async def update_board_learned_rule(board_id: int, rule_id: int, payload: dict):
        with get_session() as s:
            board = orm_get_by_id(s, KanbanBoard, board_id)
            if not board:
                raise HTTPException(404, "Board not found")
        try:
            from distr.core.orchestrator import list_learned_rules, set_learned_rule_enabled

            rules = list_learned_rules(board_id=int(board_id), enabled_only=False, limit=200)
            match = next((row for row in rules if int(row.get("id") or 0) == int(rule_id)), None)
            if not match or int(match.get("scope_id") or 0) != int(board_id):
                raise HTTPException(404, "Learned rule not found for this board")
            enabled = bool(payload.get("enabled", True))
            if not set_learned_rule_enabled(int(rule_id), enabled):
                raise HTTPException(404, "Learned rule not found")
            return JSONResponse({"success": True, "id": int(rule_id), "enabled": enabled})
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Update learned rule failed: %s", e, exc_info=True)
            raise HTTPException(500, str(e))

    @router.post("/tickets/boards/{board_id}/orchestrator-learned-rules/{rule_id}/promote")
    async def promote_board_learned_rule(board_id: int, rule_id: int, payload: dict | None = None):
        payload = payload or {}
        category = str(payload.get("category") or "general").strip().lower() or "general"
        try:
            from distr.core.orchestrator import promote_learned_rule_to_board_policy

            policy = promote_learned_rule_to_board_policy(
                board_id=int(board_id),
                rule_id=int(rule_id),
                category=category,
            )
            return JSONResponse({"success": True, "orchestrator_policy": policy})
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except Exception as exc:
            logger.error("Promote learned rule failed: %s", exc, exc_info=True)
            raise HTTPException(500, str(exc)) from exc

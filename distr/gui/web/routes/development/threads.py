"""Threads HTTP boundary. Existing URLs remain compatible."""
from fastapi import Body, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from typing import Optional
import os
import re
import asyncio
import json
import uuid
from pathlib import Path
import logging

logger = logging.getLogger(__name__)
from .models import OperatorControlRequest, StudioCheckpointDecisionRequest, StudioRoutingAssessmentRequest, StudioSkillCaptureRequest, StudioSteeringRequest, StudioTaskCreateRequest, StudioThreadArchiveRequest, StudioThreadForkRequest, StudioThreadMessageRequest, StudioThreadUpdateRequest
from distr.gui.web.security import require_internal_token_dependency, require_internal_token_request


def register_routes(router, templates):
    from .trust_routes import register_trust_routes

    register_trust_routes(router, templates)
    @router.get("/workflows/studio/tasks/{chat_id}/lifecycle",
                dependencies=[Depends(require_internal_token_dependency)])
    async def thread_lifecycle_status(chat_id: int):
        from distr.core.workflow.thread_lifecycle import thread_status

        try:
            return await asyncio.to_thread(thread_status, chat_id)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)

    @router.post("/workflows/studio/tasks/{chat_id}/lifecycle",
                 dependencies=[Depends(require_internal_token_dependency)])
    async def thread_lifecycle_action(chat_id: int, data: OperatorControlRequest):
        from distr.core.workflow.thread_lifecycle import set_thread_state

        if data.action in {"idle", "cancelled"} and not data.confirmed:
            return JSONResponse({"detail": "Confirm the exact thread and action first."}, status_code=409)
        try:
            return await asyncio.to_thread(
                set_thread_state, chat_id, data.action, actor="local operator", reason=data.reason,
            )
        except (ValueError, LookupError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404 if isinstance(exc, LookupError) else 409)

    @router.post("/workflows/studio/tasks/{chat_id}/attachments/{attachment_id}/transcript")
    async def studio_thread_attachment_transcript(chat_id: int, attachment_id: str):
        from fastapi import HTTPException
        from distr.core.incoming.transcription import transcribe_thread_attachment

        try:
            return await asyncio.to_thread(transcribe_thread_attachment, chat_id, attachment_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:
            raise HTTPException(503, 'Transcription could not be completed. Please retry.') from exc

    @router.get("/workflows/studio/tasks/{chat_id}/attachments/{attachment_id}")
    async def studio_thread_attachment(chat_id: int, attachment_id: str):
        from fastapi import HTTPException
        from fastapi.responses import FileResponse
        from distr.core.incoming.media import resolve_thread_attachment

        try:
            path, record = await asyncio.to_thread(resolve_thread_attachment, chat_id, attachment_id)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        mime = str(record['mime_type']).split(';', 1)[0].strip().lower()
        inline = mime in {'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'application/pdf'} or mime.startswith(('audio/', 'video/'))
        return FileResponse(path, media_type=mime, filename=record['name'],
                            content_disposition_type='inline' if inline else 'attachment',
                            headers={'X-Content-Type-Options': 'nosniff'})

    @router.post("/workflows/studio/attachments")
    async def upload_studio_attachment(file: UploadFile = File(...), project_id: Optional[int] = Form(None)):
        """Store a bounded chat attachment where the local development harness can read it."""
        filename = Path(str(file.filename or "attachment")).name
        suffix = Path(filename).suffix[:16]
        max_mb = max(1, int(os.environ.get("DECISIONS_STUDIO_ATTACHMENT_MAX_MB", "512")))
        max_bytes = max_mb * 1024 * 1024
        scope = str(int(project_id)) if project_id else "inbox"
        root = Path.home() / ".decisions" / "workspaces" / "projects" / scope / "attachments"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination = root / f"{uuid.uuid4().hex}{suffix}"
        size = 0
        try:
            with destination.open("wb") as output:
                while chunk := await file.read(1024 * 1024):
                    size += len(chunk)
                    if size > max_bytes:
                        output.close()
                        destination.unlink(missing_ok=True)
                        return JSONResponse({"detail": f"Attachment exceeds the {max_mb} MB limit."}, status_code=413)
                    output.write(chunk)
        except Exception:
            destination.unlink(missing_ok=True)
            raise
        return JSONResponse({
            "name": filename,
            "path": str(destination),
            "mime_type": str(file.content_type or "application/octet-stream"),
            "size": size,
        })


    @router.get("/workflows/studio/local-harness-presets")
    async def workflow_studio_local_harness_presets():
        """Return dynamic local Ollama workers from live ollama list /api/tags (no pulls)."""
        from distr.core.workflow.development_harness import available_local_harness_workers

        def _load():
            workers = available_local_harness_workers()
            available_ids = [str(row.get("id") or "") for row in workers if row.get("id")]
            return {
                "presets": workers,  # legacy key
                "workers": workers,
                "catalog": workers,
                "available_ids": available_ids,
            }

        try:
            return JSONResponse(await asyncio.to_thread(_load))
        except Exception as exc:
            logger.warning("local-harness-presets probe failed: %s", exc, exc_info=True)
            # Fail closed: empty picker when the probe errors.
            return JSONResponse({"presets": [], "workers": [], "catalog": [], "available_ids": []})

    @router.post("/workflows/studio/routing-assessment")
    async def workflow_studio_routing_assessment(data: StudioRoutingAssessmentRequest):
        """Assess operational complexity and failure signals before an automatic route is chosen."""
        from distr.core.kanban.ticket_policy import resolve_ticket_cli_route
        from distr.core.workflow.execution_mode import assess_development_request
        from distr.core.workflow.execution_router import decide_execution

        instruction = str(data.instruction or "").strip()
        assessment = await asyncio.to_thread(
            assess_development_request, instruction, ticket_title=data.ticket_title,
            ticket_description=data.ticket_description, has_images=data.has_images,
        )
        complexity, signals = assessment["complexity"], assessment["signals"]

        def resolve_route():
            if data.chat_id is None and data.ticket_id is None and not data.board_key:
                return resolve_ticket_cli_route(None, complexity), None, "", ""
            from distr.core.db import Chat, get_session
            from distr.core.db.projects import Project
            from distr.core.workflow.development_threads import development_board, development_thread_metadata

            with get_session() as db:
                ticket_id, board_key = data.ticket_id, data.board_key
                project_id = None
                if data.chat_id is not None:
                    root = db.get(Chat, data.chat_id)
                    metadata = development_thread_metadata(root) if root and root.parent_id is None else {}
                    if not metadata:
                        raise LookupError("Development thread not found.")
                    ticket_id, board_key = metadata.get("ticket_id"), metadata.get("board_key")
                    project_id = root.project_id
                board = development_board(db, ticket_id=ticket_id, board_key=board_key)
                if board is None and data.chat_id is None:
                    raise LookupError("The selected board or ticket is unavailable.")
                if project_id is None and board is not None:
                    project_id = getattr(board, "default_project_id", None)
                project = db.get(Project, int(project_id)) if project_id is not None else None
                project_hint = str(getattr(project, "name", "") or "")
                project_folder = str(getattr(project, "folder_location", "") or "")
                return (
                    resolve_ticket_cli_route(None, complexity, board=board),
                    int(project_id) if project_id is not None else None,
                    project_hint,
                    project_folder,
                )

        try:
            resolved, project_id, project_hint, project_folder = await asyncio.to_thread(resolve_route)
        except (LookupError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        route = dict(resolved)
        route.pop("complexity", None)
        if data.has_images and route.get("model") not in {"", "auto"}:
            route["model"] = "auto"
        execution_mode = await asyncio.to_thread(
            decide_execution,
            instruction,
            assessment=assessment,
            project_id=project_id,
            project_hint=project_hint,
            project_folder=project_folder,
            resolve_workflow=True,
        )
        harness = str(route.get("backend") or "pi")
        visible = str(execution_mode.get("visible_reason") or execution_mode.get("reason") or "").strip()
        engine_label = ""
        try:
            from distr.core.work_intake.engine_v2 import unified_execution_summary

            engine_summary = unified_execution_summary(
                prompt=instruction,
                route=route,
                audit_only=(str(execution_mode.get("mode") or "") == "audit"),
            )
            engine_label = str(engine_summary.get("label") or "")
        except Exception:
            engine_label = ""
        base_reason = visible or (
            f"{complexity.title()} → {harness}"
            + (f" · {execution_mode['mode']}" if execution_mode.get("mode") else "")
            + (f" with {', '.join(signals)} signals" if signals else "")
        )
        unified_reason = f"{base_reason} · {engine_label}" if engine_label else base_reason
        return JSONResponse({
            **assessment,
            "route": route,
            "execution_mode": execution_mode["mode"],
            "execution_mode_reason": unified_reason,
            "execution_mode_signals": execution_mode["signals"],
            "workflow_slug": execution_mode.get("workflow_slug"),
            "workflow_name": execution_mode.get("workflow_name"),
            "visible_reason": unified_reason,
            "reason": unified_reason,
        })


    @router.post("/workflows/studio/tasks")
    async def workflow_studio_create_task(data: StudioTaskCreateRequest, request: Request):
        """Create one durable Development thread and dispatch its IDE agent."""
        if data.worktree_path is not None:
            require_internal_token_request(request)
        prompt = str(data.prompt or "").strip()
        if not prompt:
            return JSONResponse({"detail": "A task prompt is required."}, status_code=422)
        route_mode = str(data.route_mode or "auto").strip().lower()
        from distr.core.workflow.development_harness import DevelopmentScopeChanged
        from distr.core.workflow.development_threads import (
            DevelopmentThreadConflict, normalize_autonomy_level, require_unlinked_local_ticket_scope,
        )

        local_ticket = data.ticket_id is not None and str(data.board_key or "").startswith("decisions:")
        if data.worktree_path is not None and (not local_ticket or data.workflow_id is not None):
            return JSONResponse({"detail": "A separate worktree requires a direct Development thread linked to a local ticket."},
                                status_code=422)
        autonomy_level = normalize_autonomy_level(data.autonomy_level) or str(data.autonomy_level or "").strip().lower()
        execution_profile = str(data.execution_profile or "code").strip().lower()
        if route_mode not in {"auto", "manual"}:
            return JSONResponse({"detail": "route_mode must be auto or manual"}, status_code=422)
        if autonomy_level not in {"full", "approval", "plan", "goal", "orchestrate"}:
            return JSONResponse(
                {"detail": f"Unknown autonomy level {autonomy_level!r}; expected full, goal, orchestrate, plan or approval."},
                status_code=422,
            )
        if execution_profile not in {"code", "design", "research", "operations"}:
            return JSONResponse({"detail": "Unknown execution profile"}, status_code=422)
        chat_id = None
        linked_local_ticket = False
        execution = None
        try:
            from distr.core.skills.catalog import filter_known_skill_ids
            from distr.core.chat import ChatService
            from distr.core.db import Chat, get_session
            from distr.core.db.workflow import AutoWorkflow
            from distr.core.db.kanban import KanbanTicket
            from distr.core.db.projects import Project
            from distr.core.settings import load_settings_from_db
            from distr.core.workflow.execution_mode import allocate_development_request

            with get_session() as db:
                if data.project_id is not None:
                    if db.get(Project, int(data.project_id)) is None:
                        return JSONResponse({"detail": "Selected project does not exist."}, status_code=422)
                if data.workflow_id is not None:
                    if db.get(AutoWorkflow, int(data.workflow_id)) is None:
                        return JSONResponse({"detail": "Selected workflow does not exist."}, status_code=422)
                if local_ticket:
                    try:
                        _, project_id = require_unlinked_local_ticket_scope(db, data.ticket_id, data.board_key)
                    except LookupError as exc:
                        raise DevelopmentThreadConflict(str(exc)) from exc
                    if data.project_id != project_id:
                        raise DevelopmentThreadConflict("The ticket's project changed. Refresh the board and reopen the ticket.")
                elif data.ticket_id is not None and db.get(KanbanTicket, int(data.ticket_id)) is None:
                    return JSONResponse({"detail": "Selected ticket does not exist."}, status_code=422)

            settings = load_settings_from_db()
            provider = str(
                data.provider
                or settings.get("conversational_llm_provider")
                or settings.get("agent_provider")
                or "ollama"
            ).strip()
            model_name = str(
                data.model_name
                or settings.get("conversational_llm_model")
                or settings.get("agent_model")
                or ""
            ).strip()
            title = str(data.title or data.board_ticket_title or "").strip() or None
            ticket_id = data.ticket_id
            skill_ids = filter_known_skill_ids(list(data.skill_ids or []))[:12]
            project_folder = None
            project_hint = ""
            if data.project_id is not None:
                with get_session() as db:
                    selected_project = db.get(Project, int(data.project_id))
                    if selected_project is not None:
                        project_folder = getattr(selected_project, "folder_location", None)
                        project_hint = str(getattr(selected_project, "name", "") or "")
            if data.worktree_path is not None:
                from distr.core.workflow.development_worktree import validate_development_worktree

                worktree = await asyncio.to_thread(validate_development_worktree, project_folder, data.worktree_path)
                project_folder = worktree["path"]
            allocation = await asyncio.to_thread(
                allocate_development_request,
                prompt,
                assessment=dict(data.routing_assessment or {}),
                project_hint=project_hint,
                project_id=data.project_id,
                project_folder=project_folder,
                resolve_workflow=data.workflow_id is None and data.worktree_path is None,
            )
            selected_workflow_id = data.workflow_id
            if (selected_workflow_id is None and data.worktree_path is None
                    and allocation.get("mode") == "workflow" and allocation.get("workflow_id")):
                selected_workflow_id = int(allocation["workflow_id"])
            visible_reason = str(allocation.get("visible_reason") or "").strip()
            from distr.core.workflow.studio_board import StudioBoardRequired, resolve_studio_work_board

            # Large / workflow work needs a board. If the user picked a project
            # but not a board, use or create that project's board. If they
            # picked neither, stop with a clear prompt instead of starting a
            # session that fails a few seconds later.
            try:
                if not data.board_key and data.project_id is not None:
                    resolved_board = resolve_studio_work_board(
                        project_id=data.project_id,
                        board_key=data.board_key,
                    )
                    data.board_key = resolved_board["board_key"]
                    if not data.board_provider:
                        data.board_provider = "local"
                    if data.project_id is None and resolved_board.get("project_id"):
                        data.project_id = int(resolved_board["project_id"])
                elif not data.board_key and selected_workflow_id is not None:
                    raise StudioBoardRequired(
                        "Choose a board before starting this work. "
                        "A workflow needs a board so tickets and approvals have a place to live."
                    )
            except StudioBoardRequired as exc:
                return JSONResponse(
                    {
                        "detail": str(exc),
                        "code": getattr(exc, "code", "board_required"),
                        "task": None,
                    },
                    status_code=422,
                )
            chat_id, _ = await asyncio.to_thread(
                ChatService.create_new_chat,
                llm_provider=provider,
                llm_model=model_name,
                title=title,
                starting_question=prompt,
                project_id=data.project_id,
                route_mode=route_mode,
                execution_profile=execution_profile,
                autonomy_level=autonomy_level,
                starting_metadata={"skill_ids": skill_ids} if skill_ids else None,
                activate=False,
            )
            from distr.core.workflow.development_threads import mark_development_thread
            from distr.core.db import Chat, get_session

            # Initialize only the fresh inactive row; marking cannot promote an existing conversation.
            with get_session() as db:
                root = db.get(Chat, int(chat_id))
                params = json.loads(root.params or "{}")
                params["development"] = {"source_type": "prompt"}
                root.params = json.dumps(params)
                db.commit()

            if data.incoming_source_context:
                from distr.core.incoming.source_context import register_source_context

                await asyncio.to_thread(register_source_context, int(chat_id), {
                    **data.incoming_source_context, 'project_id': data.project_id,
                })
            if data.attachments:
                from distr.core.workflow.development_harness import _safe_turn_attachments
                from distr.core.incoming.media import register_thread_attachments

                await asyncio.to_thread(register_thread_attachments, int(chat_id), _safe_turn_attachments(data.attachments))
                from distr.core.incoming.transcription import prepare_thread_transcripts
                await asyncio.to_thread(prepare_thread_transcripts, int(chat_id))

            await asyncio.to_thread(
                mark_development_thread,
                int(chat_id),
                workflow_id=selected_workflow_id,
                ticket_id=ticket_id,
                board_key=data.board_key,
                board_provider=data.board_provider,
                board_ticket_key=data.board_ticket_key,
                board_ticket_title=data.board_ticket_title,
                board_ticket_lane=data.board_ticket_lane,
                require_current_local_ticket=local_ticket,
                **({"worktree_path": project_folder} if data.worktree_path is not None else {}),
            )
            linked_local_ticket = local_ticket
            if ticket_id is None and str(data.board_key or "").startswith("decisions:"):
                from distr.core.workflow.development_threads import rebind_development_thread

                binding = await asyncio.to_thread(
                    rebind_development_thread,
                    int(chat_id),
                    title=title,
                    project_id=data.project_id,
                    board_key=data.board_key,
                    board_provider=data.board_provider or "local",
                    ticket_id=None,
                    board_ticket_key=None,
                    board_ticket_title=title or prompt[:120],
                    board_ticket_lane=None,
                )
                ticket_id = binding.get("ticket_id")
            from distr.core.workflow.development_control import update_thread_controls

            permission_mode = str(data.permission_mode or "standard").strip().lower()
            if permission_mode not in {"standard", "careful", "trusted"}:
                permission_mode = "standard"
            if autonomy_level in {"approval", "plan"} and permission_mode == "standard":
                permission_mode = "careful"
            await asyncio.to_thread(
                update_thread_controls,
                int(chat_id),
                permission_profile={"mode": permission_mode, "persisted": True},
                remote_continuation=False,
            )
            from distr.core.workflow.development_threads import update_development_model_route

            await asyncio.to_thread(
                update_development_model_route,
                int(chat_id),
                route_mode=route_mode,
                backend=str(data.backend or "").strip() if route_mode == "manual" else None,
                provider=provider if route_mode == "manual" else None,
                model_name=model_name if route_mode == "manual" else None,
                reasoning_effort=str(data.reasoning_effort or "medium").strip().lower(),
                service_tier=str(data.service_tier or "standard").strip().lower(),
            )
            if ticket_id is not None and not local_ticket:
                with get_session() as db:
                    ticket = db.get(KanbanTicket, int(ticket_id))
                    if ticket is None:
                        return JSONResponse({"detail": "Selected ticket does not exist."}, status_code=422)
                    ticket.linked_project_id = data.project_id or ticket.linked_project_id
                    ticket.source_chat_id = int(chat_id)
                    db.commit()

            should_start = autonomy_level != "approval"
            if should_start:
                from distr.core.kanban.lane_history import request_is_browser_ui
                if ticket_id is not None and request_is_browser_ui(request):
                    from distr.core.work_intake.service import record_ui_ticket_request
                    with get_session() as db:
                        ticket = db.get(KanbanTicket, int(ticket_id))
                        if ticket is not None:
                            record_ui_ticket_request(ticket, "/workflows/studio/tasks")
                            db.commit()
                if selected_workflow_id is not None:
                    from distr.core.workflow.work_dispatch import dispatch_work_item

                    run_metadata = {
                        "skill_ids": skill_ids,
                        "routing_assessment": data.routing_assessment or {},
                    }
                    if data.skip_human_checkpoints:
                        run_metadata["skip_human_checkpoints"] = True
                    if data.use_playwright:
                        run_metadata["use_playwright"] = True
                    if route_mode == "manual":
                        if str(data.backend or "").strip().lower() == "pi":
                            from distr.core.project_cli_backends.timing import resolve_pi_model_provider

                            # The chat/settings provider (e.g. OpenAI for Luna)
                            # is not a Pi provider for ``vendor/model`` ids.
                            provider = resolve_pi_model_provider(model_name, provider) or provider
                        run_metadata["model_route"] = {
                            "route_mode": "manual",
                            "backend": str(data.backend or "").strip(),
                            "provider": provider,
                            "model_name": model_name,
                            "reasoning_effort": str(data.reasoning_effort or "medium").strip().lower(),
                            "service_tier": str(data.service_tier or "standard").strip().lower(),
                        }
                        run_metadata["execution_route"] = {
                            "route_mode": "manual",
                            "backend": str(data.backend or "").strip(),
                            "model_provider": provider,
                            "model": model_name or "auto",
                            "source": "thread_model_route",
                            "complexity": str((data.routing_assessment or {}).get("complexity") or "medium"),
                        }
                    execution = await asyncio.to_thread(
                        dispatch_work_item,
                        workflow_id=int(selected_workflow_id),
                        chat_id=int(chat_id),
                        context=prompt,
                        project_id=data.project_id,
                        ticket_id=ticket_id,
                        source_type="studio_thread",
                        run_metadata=run_metadata,
                        dispatch_async=True,
                    )
                else:
                    from distr.core.workflow.development_harness import dispatch_development_prompt

                    execution = await asyncio.to_thread(
                        dispatch_development_prompt,
                        int(chat_id),
                        prompt,
                        routing_assessment={**data.routing_assessment, "route_source": "studio_preview"} if data.routing_assessment else {},
                        attachments=data.attachments or [],
                        skill_ids=skill_ids,
                        use_playwright=bool(data.use_playwright),
                        dispatch_async=True,
                    )
                if isinstance(execution, dict) and execution.get("error"):
                    # The run was rejected (e.g. another ticket is already running for
                    # this project). The chat was created above, so remove it instead of
                    # leaving an orphaned thread with no run behind.
                    try:
                        from distr.core.workflow.development_control import delete_thread

                        await asyncio.to_thread(
                            delete_thread, int(chat_id),
                            **({"delete_linked_ticket": False} if data.worktree_path is not None else {}),
                        )
                    except Exception:
                        logger.warning("Could not remove rejected studio thread %s", chat_id, exc_info=True)
                    return JSONResponse(
                        {
                            "chat_id": chat_id,
                            "detail": execution.get("error"),
                            "next_action": "Open the thread and choose another provider or project folder before retrying.",
                        },
                        status_code=409,
                    )
                from distr.core.workflow.development_control import resume_thread_time

                track_time = True
                if data.project_id is not None:
                    with get_session() as db:
                        selected_project = db.get(Project, int(data.project_id))
                        track_time = bool(selected_project is None or selected_project.start_time_tracker)
                if track_time and data.worktree_path is None:
                    await asyncio.to_thread(resume_thread_time, int(chat_id))

            with get_session() as db:
                chat = db.get(Chat, int(chat_id))
                chat_payload = {
                    "id": int(chat.id),
                    "title": chat.title or "New task",
                    "project_id": chat.project_id,
                    "provider": chat.provider,
                    "model_name": chat.model_name,
                    "route_mode": chat.route_mode or "auto",
                    "execution_profile": chat.execution_profile or "code",
                    "autonomy_level": chat.autonomy_level or "full",
                    "created_date": chat.created_date.isoformat() if chat.created_date else None,
                    "modified_date": chat.modified_date.isoformat() if chat.modified_date else None,
                }
            from distr.gui.web.workflow_events import increment_workflow_updated

            increment_workflow_updated()
            if visible_reason:
                try:
                    notice_id = await asyncio.to_thread(
                        ChatService.append_assistant_notice, int(chat_id), visible_reason, hidden=False,
                    )
                    try:
                        from distr.core.signals import signal_manager

                        signal_manager.chat_message_added.emit(int(chat_id), "assistant", visible_reason, notice_id)
                        signal_manager.chat_updated.emit(int(chat_id))
                    except Exception:
                        logger.debug("Could not emit allocation notice", exc_info=True)
                except Exception:
                    logger.warning("Could not post allocation reason on thread %s", chat_id, exc_info=True)
            return JSONResponse(
                {
                    "task": chat_payload,
                    "workflow": {"id": int(selected_workflow_id)} if selected_workflow_id is not None else None,
                    "allocation": {
                        "mode": allocation.get("mode"),
                        "reason": visible_reason,
                        "workflow_slug": allocation.get("workflow_slug"),
                        "workflow_name": allocation.get("workflow_name"),
                        "workflow_id": int(selected_workflow_id) if selected_workflow_id is not None else None,
                    },
                    "message": (
                        visible_reason
                        or (
                            "Workflow started."
                            if selected_workflow_id is not None and should_start
                            else ("Thread created." if should_start else "Thread created and waiting for approval.")
                        )
                    ),
                    "turn": execution,
                    "execution": execution,
                    "artifacts": [],
                    "plan_revision": None,
                    "started": should_start,
                }
            )
        except Exception as e:
            if isinstance(e, DevelopmentScopeChanged) and linked_local_ticket:
                return JSONResponse({"detail": str(e), "chat_id": chat_id, "task": None}, status_code=409)
            logger.error("Studio task creation failed: %s", e, exc_info=True)
            if data.worktree_path is not None and linked_local_ticket and execution is None:
                try:
                    from distr.core.workflow.development_control import delete_thread

                    await asyncio.to_thread(delete_thread, int(chat_id), delete_linked_ticket=False)
                    chat_id = None
                except Exception:
                    logger.warning("Could not remove rejected worktree thread %s", chat_id, exc_info=True)
            if chat_id is not None:
                # Never leave a half-created thread behind: the UI would
                # otherwise navigate to (or list) a thread with no run.
                try:
                    from distr.core.db import Chat, get_session

                    with get_session() as db:
                        orphan = db.get(Chat, int(chat_id))
                        if orphan is not None:
                            orphan.is_archived = True
                            db.commit()
                except Exception:
                    logger.warning("Could not archive orphan Development thread %s", chat_id, exc_info=True)
            return JSONResponse(
                {"detail": f"The thread could not be started: {e}", "task": None},
                status_code=(
                    409 if isinstance(e, (DevelopmentThreadConflict, DevelopmentScopeChanged))
                    else 422 if isinstance(e, ValueError) else 500
                ),
            )


    @router.post("/development/threads/{chat_id}/confirm-close", summary="Confirm or dismiss client sign-off closeout")
    @router.post("/workflows/studio/tasks/{chat_id}/confirm-close", include_in_schema=False)
    async def workflow_studio_confirm_close(chat_id: int, request: Request):
        """Move the linked ticket to Done (or dismiss sign-off) after explicit human confirmation."""
        import json as _json
        from datetime import datetime, timezone
        from distr.core.chat import _chat_params
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import KanbanLane, KanbanTicket, KanbanTicketAuditEntry
        from distr.core.db.workflow import DevelopmentWorkItem
        from distr.core.kanban.lane_history import is_complete_lane_name, request_is_browser_ui
        from distr.core.kanban.lifecycle import ensure_delivery_lanes

        if not request_is_browser_ui(request):
            return JSONResponse({"detail": "Confirm ticket completion from the Development thread UI."}, status_code=403)
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str((body or {}).get("action") or "close").strip().lower()
        if action not in {"close", "dismiss"}:
            return JSONResponse({"detail": "Action must be close or dismiss."}, status_code=422)
        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None or chat.parent_id is not None:
                return JSONResponse({"detail": "Development thread not found."}, status_code=404)
            params = _chat_params(chat.params)
            dev = dict(params.get("development") or {})
            signoff = dict(dev.get("client_signoff") or {})
            work_item = db.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.chat_id == int(chat_id)).first()
            ticket_id = (
                int(work_item.local_ticket_id)
                if work_item and work_item.local_ticket_id
                else (int(dev["ticket_id"]) if dev.get("ticket_id") is not None else None)
            )
            ticket = (
                db.get(KanbanTicket, ticket_id)
                if ticket_id is not None
                else db.query(KanbanTicket)
                .filter(KanbanTicket.source_chat_id == int(chat_id), KanbanTicket.merged_into_ticket_id.is_(None))
                .order_by(KanbanTicket.id.desc())
                .first()
            )
            if ticket is None:
                return JSONResponse({"detail": "No linked ticket found for this thread."}, status_code=404)
            moved_lane = None
            if action == "close":
                current_lane = db.get(KanbanLane, int(ticket.lane_id)) if ticket.lane_id else None
                board_id = int(current_lane.board_id) if current_lane is not None else None
                if board_id is not None:
                    lanes = ensure_delivery_lanes(db, board_id)
                    done_lane = (
                        lanes.get("done")
                        or lanes.get("Done")
                        or next((ln for ln in lanes.values() if is_complete_lane_name(getattr(ln, "name", ""))), None)
                    )
                    if done_lane is not None:
                        ticket.lane_id = int(done_lane.id)
                        moved_lane = str(done_lane.name or "Done")
                ticket.workflow_status = "completed"
                if work_item is not None and moved_lane:
                    work_item.ticket_lane = moved_lane
                dev["board_ticket_lane"] = moved_lane or "Done"
                db.add(KanbanTicketAuditEntry(
                    ticket_id=int(ticket.id),
                    execution_lane="development",
                    status="completed",
                    summary="client_signoff_closed",
                    details=f"the owner confirmed moving ticket #{ticket.id} to {moved_lane or 'Done'} after client sign-off.",
                ))
            else:
                db.add(KanbanTicketAuditEntry(
                    ticket_id=int(ticket.id),
                    execution_lane="development",
                    status="completed",
                    summary="client_signoff_dismissed",
                    details=f"the owner kept ticket #{ticket.id} open after client sign-off.",
                ))
            signoff["pending"] = False
            signoff["resolved_action"] = action
            signoff["resolved_at"] = datetime.now(timezone.utc).isoformat()
            dev["client_signoff"] = signoff
            params["development"] = dev
            chat.params = _json.dumps(params, ensure_ascii=False, default=str)
            resolved_ticket_id = int(ticket.id)
            db.commit()
        return JSONResponse({
            "success": True,
            "chat_id": int(chat_id),
            "ticket_id": resolved_ticket_id,
            "action": action,
            "lane": moved_lane,
        })

    @router.post("/development/threads/{chat_id}/approve-go", summary="Approve a queued ticket and start execution")
    @router.post("/workflows/studio/tasks/{chat_id}/approve-go", include_in_schema=False)
    async def workflow_studio_approve_go(chat_id: int, request: Request):
        """Approve a ticket waiting on the owner's go and start its Development execution."""
        from distr.core.db import Chat, get_session
        from distr.core.db.kanban import KanbanTicket
        from distr.core.db.workflow import DevelopmentWorkItem
        from distr.core.kanban.lane_history import request_is_browser_ui
        from distr.core.work_intake.service import record_ui_ticket_request
        from distr.core.workflow.development_harness import dispatch_development_prompt
        from distr.core.workflow.development_threads import development_thread_metadata

        if not request_is_browser_ui(request):
            return JSONResponse({"detail": "Approve from the Development thread UI."}, status_code=403)
        with get_session() as db:
            chat = db.get(Chat, int(chat_id))
            if chat is None or chat.parent_id is not None:
                return JSONResponse({"detail": "Development thread not found."}, status_code=404)
            metadata = development_thread_metadata(chat)
            if not metadata:
                return JSONResponse({"detail": "This conversation is not a development thread."}, status_code=409)
            work_item = db.query(DevelopmentWorkItem).filter(DevelopmentWorkItem.chat_id == int(chat_id)).first()
            ticket_id = (
                int(work_item.local_ticket_id)
                if work_item and work_item.local_ticket_id
                else (int(metadata["ticket_id"]) if metadata.get("ticket_id") is not None else None)
            )
            ticket = (
                db.get(KanbanTicket, ticket_id)
                if ticket_id is not None
                else db.query(KanbanTicket)
                .filter(KanbanTicket.source_chat_id == int(chat_id), KanbanTicket.merged_into_ticket_id.is_(None))
                .order_by(KanbanTicket.id.desc())
                .first()
            )
            if ticket is None:
                return JSONResponse({"detail": "No linked ticket found for this thread."}, status_code=404)
            record_ui_ticket_request(ticket, "/workflows/studio/tasks/{chat_id}/approve-go")
            resolved_ticket_id = int(ticket.id)
            last_user = (
                db.query(Chat)
                .filter(Chat.parent_id == int(chat_id), Chat.is_hidden.is_(False), Chat.input.isnot(None))
                .order_by(Chat.id.desc())
                .first()
            )
            prompt = str(last_user.input or "").strip() if last_user else ""
            if not prompt:
                prompt = f"Start ticket #{resolved_ticket_id}."
            db.commit()
        execution = await asyncio.to_thread(
            dispatch_development_prompt,
            int(chat_id),
            prompt,
            dispatch_async=True,
        )
        return JSONResponse({
            "success": True,
            "chat_id": int(chat_id),
            "ticket_id": resolved_ticket_id,
            "execution": execution,
        })

    @router.post("/development/threads/{chat_id}/messages", summary="Send a message to a Development thread")
    @router.post("/workflows/studio/tasks/{chat_id}/messages", include_in_schema=False)
    async def workflow_studio_message(chat_id: int, data: StudioThreadMessageRequest, wait: bool = False, timeout: Optional[float] = None, request: Request = None):
        """Route a Development message directly to its persistent IDE harness."""
        from distr.core.incoming.proposals import (
            MergeHandoffPending, ReviewedMergeAttachmentUnavailable, restore_reviewed_thread_merge_attachments,
        )
        from distr.core.workflow.development_harness import (
            DevelopmentExecutionBusy, DevelopmentScopeChanged, require_direct_execution_available,
        )

        message = str(data.message or "").strip()
        if not message:
            return JSONResponse({"detail": "A development instruction is required."}, status_code=422)
        try:
            from distr.core.skills.catalog import filter_known_skill_ids
            from distr.core.chat import ChatService
            from distr.core.db import Chat, get_session
            from distr.core.workflow.development_threads import development_thread_metadata

            with get_session() as db:
                chat = db.get(Chat, int(chat_id))
                if chat is None or chat.parent_id is not None:
                    return JSONResponse({"detail": "Development thread not found."}, status_code=404)
                metadata = development_thread_metadata(chat)
                if metadata.get("source_type") == "plan_workspace":
                    return JSONResponse({"detail": "Continue this conversation in Plan so edits remain scoped to planning artifacts."}, status_code=409)
                if not metadata:
                    return JSONResponse({"detail": "This conversation is not a development thread."}, status_code=409)
                autonomy_level = str(chat.autonomy_level or "full").strip().lower()
                project_id = int(chat.project_id) if chat.project_id is not None else None
            skill_ids = filter_known_skill_ids(list(data.skill_ids or []))[:12]
            from distr.core.chat import is_duplicate_pending_input

            if await asyncio.to_thread(is_duplicate_pending_input, int(chat_id), message):
                logger.info("Studio message ignored: identical pending input for thread %s", chat_id)
                return JSONResponse({"success": True, "duplicate": True, "started": False, "message": "Already sent; waiting for the reply."})
            workflow_id = int(metadata.get("workflow_id") or 0) or None
            from distr.core.kanban.lane_history import request_is_browser_ui
            if metadata.get("ticket_id") is not None and autonomy_level != "approval" and request_is_browser_ui(request):
                from distr.core.db.kanban import KanbanTicket
                from distr.core.work_intake.service import record_ui_ticket_request
                with get_session() as db:
                    ticket = db.get(KanbanTicket, int(metadata["ticket_id"]))
                    if ticket is not None:
                        record_ui_ticket_request(ticket, "/workflows/studio/tasks/{chat_id}/messages")
                        db.commit()
            direct = autonomy_level != "approval" and workflow_id is None
            save_with_claim = direct and str(metadata.get("source_type") or "").lower() != "automation"
            save_with_workflow = workflow_id is not None and autonomy_level != "approval"
            retry_dispatch_owner = None
            if direct:
                existing_execution = metadata.get("execution")
                if isinstance(existing_execution, dict):
                    require_direct_execution_available(existing_execution)
                retry = re.match(r"^retry ticket\s*#?(\d+)\b", message, re.IGNORECASE)
                if retry and metadata.get("ticket_id") is not None:
                    if int(retry[1]) != int(metadata["ticket_id"]) or not request_is_browser_ui(request):
                        return JSONResponse({"detail": "Retry the linked ticket from its Development thread."},
                                            status_code=409)
                    from distr.core.work_intake.service import authorize_direct_ticket_retry

                    try:
                        with get_session() as db:
                            retry_dispatch_owner = authorize_direct_ticket_retry(
                                db, int(retry[1]), int(chat_id), project_id, allow_completed_followup=True,
                                allow_interrupted_workflow=True,
                            )
                    except ValueError as exc:
                        return JSONResponse({"detail": str(exc)}, status_code=409)
                elif metadata.get("ticket_id") is not None and request_is_browser_ui(request):
                    from distr.core.work_intake.service import authorize_direct_ticket_retry

                    try:
                        with get_session() as db:
                            retry_dispatch_owner = authorize_direct_ticket_retry(
                                db, int(metadata["ticket_id"]), int(chat_id), project_id,
                                allow_completed_followup=True,
                            )
                    except ValueError:
                        retry_dispatch_owner = None
            elif workflow_id is not None and autonomy_level != "approval" and project_id is not None:
                await asyncio.to_thread(restore_reviewed_thread_merge_attachments, int(chat_id), project_id)
            turn_id = None
            if not save_with_claim and not save_with_workflow:
                turn_id = await asyncio.to_thread(
                    ChatService.add_user_message,
                    int(chat_id),
                    message,
                    metadata={"skill_ids": skill_ids} if skill_ids else None,
                )
            if autonomy_level == "approval":
                return JSONResponse(
                    {
                        "success": True,
                        "execution": None,
                        "started": False,
                        "turn_id": turn_id,
                        "message": "Instruction saved and waiting for approval.",
                    }
                )

            from distr.core.workflow.dispatcher.continuations import resume_waiting_thread_reply

            resumed_waiting = await asyncio.to_thread(
                resume_waiting_thread_reply,
                int(chat_id),
                message,
                ticket_id=metadata.get("ticket_id"),
            )
            if resumed_waiting is not None:
                if not resumed_waiting.get("resumed"):
                    return JSONResponse(
                        {"detail": str(resumed_waiting.get("error") or "Could not resume waiting worker")},
                        status_code=int(resumed_waiting.get("status_code") or 409),
                    )
                if turn_id is None:
                    turn_id = await asyncio.to_thread(
                        ChatService.add_user_message,
                        int(chat_id),
                        message,
                        metadata={"skill_ids": skill_ids} if skill_ids else None,
                    )
                from distr.gui.web.workflow_events import increment_workflow_updated

                increment_workflow_updated()
                return JSONResponse(
                    {
                        "success": True,
                        "resumed": True,
                        "run_id": resumed_waiting["run_id"],
                        "execution": resumed_waiting.get("execution"),
                        "started": True,
                        "turn_id": turn_id,
                    }
                )

            if workflow_id is not None:
                from distr.core.workflow.relaunch_guard import relaunch_decision
                from distr.core.workflow.work_dispatch import dispatch_work_item

                relaunch = await asyncio.to_thread(relaunch_decision, int(chat_id), workflow_id, message)
                if not relaunch.get("allow", True):
                    turn_id = await asyncio.to_thread(
                        ChatService.add_user_message, int(chat_id), message,
                        metadata={"skill_ids": skill_ids} if skill_ids else None,
                    )
                    await asyncio.to_thread(
                        ChatService.append_assistant_notice,
                        int(chat_id),
                        str(relaunch.get("notice") or ""),
                    )
                    return JSONResponse(
                        {
                            "success": True,
                            "execution": None,
                            "started": False,
                            "turn_id": turn_id,
                            "requires_resume": True,
                            "previous_run_id": relaunch.get("previous_run_id"),
                            "message": str(relaunch.get("notice") or ""),
                        }
                    )
                run_metadata = dict(relaunch.get("inherit") or {})
                if skill_ids:
                    run_metadata["skill_ids"] = skill_ids
                if data.routing_assessment:
                    run_metadata["routing_assessment"] = data.routing_assessment
                run_metadata.setdefault("skill_ids", skill_ids)
                run_metadata.setdefault("routing_assessment", {})
                if relaunch.get("previous_run_id"):
                    run_metadata["resumed_from_run_id"] = relaunch["previous_run_id"]
                execution = await asyncio.to_thread(
                    dispatch_work_item,
                    workflow_id=workflow_id,
                    chat_id=int(chat_id),
                    context=message,
                    project_id=project_id,
                    ticket_id=metadata.get("ticket_id"),
                    source_type="studio_thread",
                    run_metadata=run_metadata,
                    dispatch_async=True,
                    save_prompt=True,
                )
                turn_id = execution.get("turn_id")
            else:
                from distr.core.workflow.development_harness import dispatch_development_prompt

                execution = await asyncio.to_thread(
                    dispatch_development_prompt,
                    int(chat_id),
                    message,
                    routing_assessment={**data.routing_assessment, "route_source": "studio_preview"} if data.routing_assessment else {},
                    attachments=data.attachments or [],
                    skill_ids=skill_ids,
                    use_playwright=bool(data.use_playwright),
                    dispatch_async=True,
                    save_prompt=save_with_claim,
                    retry_dispatch_owner=retry_dispatch_owner,
                )
                if save_with_claim:
                    turn_id = execution.get("turn_id")
            if isinstance(execution, dict) and execution.get("error"):
                code = execution.get("code")
                if save_with_workflow and not code:
                    code = "development_workflow_launch_blocked"
                if not save_with_workflow:
                    await asyncio.to_thread(
                        ChatService.append_assistant_notice,
                        int(chat_id),
                        f"Execution could not start: {execution['error']}",
                    )
                return JSONResponse({"detail": execution["error"], **({"code": code} if code else {})}, status_code=409)
            if isinstance(execution, dict) and execution.get("execution_mode") == "automation_control":
                return JSONResponse({
                    "success": True, "started": False, "turn_id": turn_id,
                    "execution": execution, "message": execution.get("message", ""),
                })
            from distr.core.workflow.development_control import resume_thread_time

            track_time = True
            if project_id is not None:
                from distr.core.db.projects import Project

                with get_session() as db:
                    selected_project = db.get(Project, int(project_id))
                    track_time = bool(selected_project is None or selected_project.start_time_tracker)
            if track_time and metadata.get("ticket_id") is None and metadata.get("worktree") is None:
                await asyncio.to_thread(resume_thread_time, int(chat_id))
            from distr.gui.web.workflow_events import increment_workflow_updated

            increment_workflow_updated()
            response_payload = {"success": True, "execution": execution, "turn": execution, "started": True, "turn_id": turn_id}
            if turn_id is not None:
                from distr.gui.web.routes.api_extensions import turn_response_fields

                response_payload.update(
                    await turn_response_fields(int(chat_id), turn_id=int(turn_id), wait=bool(wait), timeout=timeout)
                )
            return JSONResponse(response_payload)
        except ReviewedMergeAttachmentUnavailable as exc:
            return JSONResponse({"code": "proposal_attachment_unavailable", "detail": str(exc)}, status_code=409)
        except MergeHandoffPending as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except DevelopmentScopeChanged as exc:
            return JSONResponse({"code": "development_scope_changed", "detail": str(exc)}, status_code=409)
        except DevelopmentExecutionBusy as exc:
            return JSONResponse({"code": "development_execution_busy", "detail": str(exc)}, status_code=409)
        except Exception as exc:
            logger.error("Studio development message failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.get("/workflows/studio/tasks/{chat_id}/execution")
    async def workflow_studio_execution(chat_id: int):
        try:
            from distr.core.turn_runtime.service import active_turn_stop_pending, native_steering_available
            from distr.core.workflow.development_harness import (
                ACTIVE_EXECUTION_STATUSES, development_execution_state, exact_development_stop_target,
            )

            state = await asyncio.to_thread(development_execution_state, int(chat_id))
            from distr.core.stale_owner_reconcile import view_thread_execution

            state = view_thread_execution(int(chat_id), state)
            active_turn = state.get("turn_id")
            if (state.get("runtime_id") in {"native", "cli_harness"} and type(active_turn) is int
                    and state.get("status") in ACTIVE_EXECUTION_STATUSES and not state.get("completed_at")):
                state = {**state, "stop_pending": active_turn_stop_pending(chat_id, active_turn)}
            stop = exact_development_stop_target(state)
            turn_id = stop.get("turn_id") if stop else None
            steer = {"turn_id": turn_id} if turn_id and native_steering_available(chat_id, turn_id) else None
            if state.get("direct") is False and str(state.get("status") or "").lower() == "waiting" and not state.get("completed_at"):
                from distr.core.workflow.interactions import development_pending_interactions, telegram_checkpoint_delivery_status

                pending = await asyncio.to_thread(
                    development_pending_interactions, run_id=state["id"], development_chat_id=chat_id,
                )
                if len(pending) == 1:
                    item = pending[0]
                    if item["status"] == "resolving":
                        state["checkpoint_decision_pending"] = True
                    elif item["status"] == "unconfirmed":
                        state["checkpoint_decision_unconfirmed"] = True
                    else:
                        try:
                            allowed = json.loads(item["allowed_actions"] or "[]")
                        except (TypeError, ValueError):
                            allowed = []
                        allowed = [action for action in allowed if isinstance(action, str)] if isinstance(allowed, list) else []
                        if item["kind"] == "qualification_telegram_voice":
                            allowed = [action for action in allowed if action != "continue"]
                        if allowed:
                            state["checkpoint"] = {
                                "token": item["token"], "allowed_actions": allowed,
                                "telegram_delivery": telegram_checkpoint_delivery_status(item),
                            }
                            if item.get("review_notice"):
                                state["waiting_prompt"] = item["review_notice"]
            summary_source = str(state.get("response") or state.get("summary") or state.get("waiting_prompt") or "")
            if summary_source or state.get("status"):
                from distr.core.comms.thread_summary import build_thread_executive_summary

                exec_status = str(state.get("status") or "completed").strip().lower()
                state = {
                    **state,
                    "executive_summary": build_thread_executive_summary(
                        summary_source,
                        status=exec_status,
                        verification=state.get("verification") if isinstance(state.get("verification"), dict) else None,
                        needs_input=bool(state.get("checkpoint") or exec_status in {"waiting", "blocked", "needs_input"}),
                    ),
                }
            return JSONResponse({**state, "stop_pending": state.get("stop_pending") is True,
                                 "exact_stop": stop, "exact_steer": steer})
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except Exception as exc:
            logger.error("Studio execution state failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/execution/checkpoint",
                 dependencies=[Depends(require_internal_token_dependency)])
    async def workflow_studio_checkpoint_decision(chat_id: int, data: StudioCheckpointDecisionRequest):
        from distr.core.workflow.development_harness import development_execution_state
        from distr.core.workflow.interactions import resolve_interaction

        headers = {"Cache-Control": "no-store"}
        try:
            state = await asyncio.to_thread(development_execution_state, chat_id)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404, headers=headers)
        can_claim = (state.get("direct") is False and state.get("id") == data.run_id
                     and state.get("status") == "waiting" and not state.get("completed_at"))
        response = data.response_text.strip()
        if data.action == "feedback" and not response:
            return JSONResponse({"detail": "Enter revision guidance before submitting."}, status_code=422, headers=headers)
        result = await asyncio.to_thread(
            resolve_interaction, token=data.token, action=data.action, response_text=response,
            source="web", resolver_id="paired-app-view", background=True,
            development_scope=(chat_id, data.run_id), allow_new_claim=can_claim,
        )
        if result.get("error"):
            error = {"detail": result["error"]}
            if result.get("code"):
                error["code"] = result["code"]
            return JSONResponse(error, status_code=result.get("status_code", 409), headers=headers)
        return JSONResponse(result, headers=headers)


    @router.get("/workflows/studio/tasks/{chat_id}/execution/client-reply",
                dependencies=[Depends(require_internal_token_dependency)])
    async def workflow_studio_client_reply_review(chat_id: int, run_id: int = Query(gt=0)):
        from distr.core.workflow.development_harness import development_client_reply_review

        headers = {"Cache-Control": "no-store"}
        try:
            review = await asyncio.to_thread(development_client_reply_review, chat_id, run_id)
            return JSONResponse(review, headers=headers)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404, headers=headers)


    @router.post("/workflows/studio/tasks/{chat_id}/execution/stop")
    async def workflow_studio_stop_execution(
        chat_id: int, execution_session_id: Optional[int] = Body(default=None, embed=True, gt=0),
    ):
        try:
            from distr.core.workflow.development_harness import stop_development_execution

            options = {"expected_session_id": execution_session_id} if execution_session_id is not None else {}
            result = await asyncio.to_thread(stop_development_execution, int(chat_id), **options)
            if result.get("stop_requested") is False:
                return JSONResponse({"detail": "This worker is no longer available to stop."}, status_code=409)
            return JSONResponse(result)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except Exception as exc:
            logger.error("Studio execution stop failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)

    @router.post("/workflows/studio/tasks/{chat_id}/execution/stop-exact")
    async def workflow_studio_stop_exact_execution(
        chat_id: int, execution_session_id: Optional[int] = Body(default=None, gt=0),
        workflow_run_id: Optional[int] = Body(default=None, gt=0),
        turn_id: Optional[int] = Body(default=None, gt=0),
    ):
        from distr.core.workflow.development_harness import stop_development_execution

        options = {name: value for name, value in (
            ("expected_session_id", execution_session_id),
            ("expected_workflow_run_id", workflow_run_id),
            ("expected_turn_id", turn_id),
        ) if value is not None}
        if len(options) != 1:
            return JSONResponse({"detail": "Choose one execution to stop."}, status_code=422)
        try:
            result = await asyncio.to_thread(stop_development_execution, int(chat_id), **options)
            if not result.get("stop_requested"):
                return JSONResponse({"detail": "This run changed or is no longer available to stop."}, status_code=409)
            return JSONResponse({"stop_requested": True, "stopped": bool(result.get("stopped"))})
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except Exception:
            logger.exception("Studio exact stop failed for thread %s", chat_id)
            return JSONResponse({"detail": "The stop request could not be confirmed."}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/execution/steer-exact")
    async def workflow_studio_steer_exact_execution(chat_id: int, data: StudioSteeringRequest):
        from distr.core.workflow.development_control import steer_exact_turn

        try:
            command = await asyncio.to_thread(
                steer_exact_turn, chat_id, data.turn_id, data.expected_project_id, data.submission_id, data.content,
            )
            return JSONResponse({
                "chat_id": command["chat_id"], "turn_id": data.turn_id, "submission_id": command["source_ref"],
                "status": command["status"], "summary": command["result_summary"],
            })
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except Exception:
            logger.exception("Studio exact steering could not be confirmed for thread %s", chat_id)
            return JSONResponse({"detail": "The steering request could not be confirmed."}, status_code=503)


    @router.get("/workflows/studio/tasks/{chat_id}/execution/steer-exact")
    async def workflow_studio_steering_receipt(
        chat_id: int, turn_id: int = Query(gt=0), expected_project_id: int = Query(gt=0),
        submission_id: str = Query(pattern=r"^[a-f0-9]{32}$"),
    ):
        from distr.core.workflow.development_control import exact_steering_receipt

        try:
            return JSONResponse(await asyncio.to_thread(
                exact_steering_receipt, chat_id, turn_id, expected_project_id, submission_id,
            ), headers={"Cache-Control": "no-store"})
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except Exception:
            logger.exception("Studio steering receipt lookup failed for thread %s", chat_id)
            return JSONResponse({"detail": "The steering receipt could not be checked."}, status_code=503)


    @router.get("/workflows/studio/tasks/{chat_id}/execution/changes")
    async def workflow_studio_execution_changes(chat_id: int):
        try:
            from distr.core.workflow.development_harness import development_change_review

            return JSONResponse(await asyncio.to_thread(development_change_review, int(chat_id)))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except Exception as exc:
            logger.error("Studio change review failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/execution/changes/undo")
    async def workflow_studio_undo_execution_changes(chat_id: int):
        try:
            from distr.core.workflow.development_harness import undo_development_changes

            return JSONResponse(await asyncio.to_thread(undo_development_changes, int(chat_id)))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except Exception as exc:
            logger.error("Studio change undo failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/execution/changes/revert-hunk")
    async def workflow_studio_revert_hunk(chat_id: int, payload: dict):
        try:
            from distr.core.workflow.development_harness import revert_development_hunk

            file_path = str(payload.get("path") or "").strip()
            raw_index = payload.get("hunk_index")
            hunk_index = None if raw_index is None else int(raw_index)
            return JSONResponse(
                await asyncio.to_thread(revert_development_hunk, int(chat_id), file_path, hunk_index)
            )
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except Exception as exc:
            logger.error("Studio hunk revert failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/execution/changes/comment")
    async def workflow_studio_diff_comment(chat_id: int, payload: dict):
        """Format inline diff review comment(s) for direct agent steering or composer insertion."""
        comments = payload.get("comments")
        if not isinstance(comments, list) or not comments:
            single = str(payload.get("comment") or "").strip()
            if not single:
                return JSONResponse({"detail": "A review comment is required."}, status_code=400)
            comments = [payload]
        blocks = []
        for item in comments:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "").strip()
            comment = str(item.get("comment") or "").strip()
            if not comment:
                continue
            line_ref = ""
            start_line = item.get("start_line") or item.get("line")
            end_line = item.get("end_line")
            if start_line:
                line_ref = f":{start_line}" + (f"-{end_line}" if end_line and end_line != start_line else "")
            excerpt = str(item.get("excerpt") or "").rstrip()
            header = f"- `{path}{line_ref}`" if path else "- Review note"
            if excerpt:
                blocks.append(f"{header}\n  > `{excerpt[:240]}`\n  {comment}")
            else:
                blocks.append(f"{header}: {comment}")
        if not blocks:
            return JSONResponse({"detail": "A review comment is required."}, status_code=400)
        formatted = "Please address these inline diff review comments:\n\n" + "\n\n".join(blocks)
        return JSONResponse({"ok": True, "chat_id": int(chat_id), "prompt": formatted, "count": len(blocks)})


    @router.get("/projects/{project_id}/files/search")
    async def development_project_file_search(project_id: int, q: str = "", limit: int = 30):
        """Fast fuzzy file search inside a project workspace (ripgrep with os.walk fallback)."""
        import os
        import subprocess
        from pathlib import Path
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        def _search():
            with get_session() as db:
                project = db.get(Project, int(project_id))
                if project is None:
                    raise LookupError("Project not found.")
                folder = str(project.folder_location or "").strip()
            if not folder:
                return {"project_id": int(project_id), "root": "", "files": []}
            root = Path(folder).expanduser().resolve()
            if not root.is_dir():
                return {"project_id": int(project_id), "root": str(root), "files": []}

            raw_paths: list[str] = []
            try:
                proc = subprocess.run(
                    ["rg", "--files", "--hidden", "--glob", "!.git/*", "--glob", "!node_modules/*", "--glob", "!__pycache__/*"],
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if proc.returncode in (0, 1) and proc.stdout:
                    raw_paths = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
            except Exception:
                raw_paths = []

            if not raw_paths:
                skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "target", ".pytest_cache", "dist", "build"}
                for dirpath, dirnames, filenames in os.walk(root):
                    dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".git")]
                    rel_dir = Path(dirpath).relative_to(root)
                    for fname in filenames:
                        rel = str(rel_dir / fname) if str(rel_dir) != "." else fname
                        raw_paths.append(rel.replace("\\", "/"))
                        if len(raw_paths) >= 15000:
                            break
                    if len(raw_paths) >= 15000:
                        break

            query = str(q or "").strip().lower()
            cap = max(1, min(100, int(limit or 30)))

            def _score(rel_path: str) -> int:
                if not query:
                    return 1
                low = rel_path.lower()
                name = low.rsplit("/", 1)[-1]
                if name == query:
                    return 1000
                if name.startswith(query):
                    return 800 - len(name)
                if query in name:
                    return 600 - name.index(query)
                if query in low:
                    return 400 - low.index(query)
                qi = 0
                streak = 0
                pts = 0
                for ch in low:
                    if qi < len(query) and ch == query[qi]:
                        qi += 1
                        streak += 1
                        pts += 4 + streak * 2
                    else:
                        streak = 0
                return pts if qi == len(query) else 0

            scored = []
            for p in raw_paths:
                s = _score(p)
                if s > 0:
                    scored.append((s, len(p), p))
            scored.sort(key=lambda item: (-item[0], item[1], item[2]))
            items = []
            for _, _, rel in scored[:cap]:
                parts = rel.rsplit("/", 1)
                items.append({
                    "path": rel,
                    "name": parts[-1],
                    "dir": parts[0] if len(parts) > 1 else "",
                })
            return {"project_id": int(project_id), "root": str(root), "files": items}

        try:
            return JSONResponse(await asyncio.to_thread(_search))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except Exception as exc:
            logger.error("Project file search failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.get("/projects/{project_id}/files/read")
    async def development_project_file_read(project_id: int, path: str = "", line: int = 1, max_lines: int = 400):
        """Read a bounded text slice of a project file for the File Peek drawer."""
        from pathlib import Path
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.workflow.development_harness.git_changes import _language_for_path

        def _read():
            with get_session() as db:
                project = db.get(Project, int(project_id))
                if project is None:
                    raise LookupError("Project not found.")
                folder = str(project.folder_location or "").strip()
            if not folder:
                raise LookupError("Project folder is not configured.")
            root = Path(folder).expanduser().resolve()
            raw_rel = str(path or "").strip()
            if not raw_rel:
                raise ValueError("A file path is required.")
            cand = Path(raw_rel).expanduser()
            target = cand.resolve() if cand.is_absolute() else (root / raw_rel.removeprefix("./")).resolve()
            try:
                rel = str(target.relative_to(root))
            except ValueError as exc:
                raise ValueError("Requested file is outside the project workspace.") from exc
            if not target.is_file():
                raise LookupError(f"File not found: {rel}")
            raw_bytes = target.read_bytes()
            if b"\x00" in raw_bytes[:4096]:
                return {
                    "path": rel,
                    "language": "",
                    "binary": True,
                    "total_lines": 0,
                    "start_line": 1,
                    "focus_line": max(1, int(line or 1)),
                    "lines": [],
                    "truncated": False,
                }
            all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
            total = len(all_lines)
            cap = max(20, min(1000, int(max_lines or 400)))
            focus = max(1, min(max(1, total), int(line or 1)))
            start = max(1, focus - cap // 3) if total > cap else 1
            end = min(total, start + cap - 1)
            return {
                "path": rel,
                "language": _language_for_path(rel),
                "binary": False,
                "total_lines": total,
                "start_line": start,
                "focus_line": focus,
                "lines": all_lines[start - 1 : end],
                "truncated": end < total or start > 1,
            }

        try:
            return JSONResponse(await asyncio.to_thread(_read))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except Exception as exc:
            logger.error("Project file read failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)

    @router.get("/projects/{project_id}/files/media")
    async def development_project_file_media(project_id: int, path: str = ""):
        """Stream a workspace-scoped image, video, or audio file for inline thread preview."""
        import mimetypes
        from pathlib import Path
        from fastapi.responses import FileResponse
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        allowed_exts = {
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".avif", ".svg",
            ".mp4", ".webm", ".mov", ".m4v",
            ".wav", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".aac", ".flac",
        }

        def _resolve_media():
            with get_session() as db:
                project = db.get(Project, int(project_id))
                if project is None:
                    raise LookupError("Project not found.")
                folder = str(project.folder_location or "").strip()
            if not folder:
                raise LookupError("Project folder is not configured.")
            root = Path(folder).expanduser().resolve()
            raw_path = str(path or "").strip()
            if not raw_path:
                raise ValueError("A media path is required.")
            cand = Path(raw_path).expanduser()
            target = cand.resolve() if cand.is_absolute() else (root / raw_path.removeprefix("./")).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise ValueError("Requested media file is outside the project workspace.") from exc
            if not target.is_file():
                raise LookupError(f"Media file not found: {raw_path}")
            if target.suffix.lower() not in allowed_exts:
                raise ValueError("Unsupported media file type.")
            mime, _ = mimetypes.guess_type(str(target))
            return target, mime or "application/octet-stream"

        try:
            target, mime = await asyncio.to_thread(_resolve_media)
            headers = {"X-Content-Type-Options": "nosniff"}
            if target.suffix.lower() == ".svg":
                headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
            return FileResponse(str(target), media_type=mime, headers=headers)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except Exception as exc:
            logger.error("Project media preview failed: %s", exc, exc_info=True)
            return JSONResponse({"detail": str(exc)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/clear-context")
    async def workflow_studio_clear_context(chat_id: int):
        try:
            from distr.core.workflow.development_control import clear_thread_context

            return JSONResponse(await asyncio.to_thread(clear_thread_context, chat_id))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)


    @router.post("/workflows/studio/tasks/{chat_id}/fork")
    async def workflow_studio_fork_thread(chat_id: int, data: StudioThreadForkRequest):
        try:
            from distr.core.workflow.development_control import fork_thread

            return JSONResponse(
                await asyncio.to_thread(fork_thread, chat_id, title=data.title)
            )
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except Exception as e:
            logger.error("Studio fork failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.delete("/workflows/studio/tasks/{chat_id}")
    async def workflow_studio_delete_thread(
        chat_id: int,
        delete_linked_ticket: bool = True,
    ):
        try:
            from distr.core.workflow.development_control import delete_thread

            return JSONResponse(
                await asyncio.to_thread(
                    delete_thread,
                    chat_id,
                    delete_linked_ticket=delete_linked_ticket,
                )
            )
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Studio delete failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.patch("/workflows/studio/tasks/{chat_id}")
    async def workflow_studio_update_thread(chat_id: int, data: StudioThreadUpdateRequest):
        """Rename a thread or explicitly update its ticket relationship."""
        try:
            from distr.core.workflow.development_threads import rebind_development_thread, update_development_thread_settings

            scope_fields = {"project_id", "board_key", "board_provider", "ticket_id", "board_ticket_key"} & data.model_fields_set
            if scope_fields:
                result = await asyncio.to_thread(
                    rebind_development_thread,
                    chat_id,
                    title=data.title,
                    project_id=data.project_id,
                    board_key=data.board_key,
                    board_provider=data.board_provider,
                    ticket_id=data.ticket_id,
                    board_ticket_key=data.board_ticket_key,
                    board_ticket_title=data.board_ticket_title,
                    board_ticket_lane=data.board_ticket_lane,
                    permission_profile=data.permission_profile,
                    remote_continuation=data.remote_continuation,
                    _scope_fields=scope_fields,
                )
            else:
                result = await asyncio.to_thread(
                    update_development_thread_settings,
                    chat_id,
                    title=data.title,
                    permission_profile=data.permission_profile,
                    remote_continuation=data.remote_continuation,
                )
            return JSONResponse({
                **result,
                "status": "updated",
                "summary": "Development thread and work scope saved.",
            })
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except Exception as e:
            logger.error("Studio thread update failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/archive")
    async def workflow_studio_archive_thread(chat_id: int, data: StudioThreadArchiveRequest):
        try:
            from distr.core.workflow.development_control import archive_thread

            return JSONResponse(await asyncio.to_thread(archive_thread, chat_id, archived=data.archived))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Studio archive failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.get("/workflows/studio/tasks/{chat_id}/export")
    async def workflow_studio_export_thread(chat_id: int):
        try:
            from distr.core.workflow.development_control import thread_export

            return JSONResponse(await asyncio.to_thread(thread_export, chat_id, redacted=True))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Studio export failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/snapshots")
    async def workflow_studio_create_snapshot(chat_id: int):
        try:
            from distr.core.workflow.development_control import create_shared_snapshot

            return JSONResponse(await asyncio.to_thread(create_shared_snapshot, chat_id), status_code=201)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Studio snapshot failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.get("/workflows/studio/shared/{token}")
    async def workflow_studio_shared_snapshot(token: str):
        try:
            from distr.core.workflow.development_control import get_shared_snapshot

            snapshot = await asyncio.to_thread(get_shared_snapshot, token)
            if snapshot is None:
                return JSONResponse({"detail": "Snapshot not found."}, status_code=404)
            return JSONResponse(snapshot)
        except Exception as e:
            logger.error("Studio shared snapshot failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.post("/workflows/studio/tasks/{chat_id}/skills")
    async def workflow_studio_capture_skill(chat_id: int, data: StudioSkillCaptureRequest):
        try:
            from distr.core.workflow.development_control import capture_execution_skill

            return JSONResponse(
                await asyncio.to_thread(
                    capture_execution_skill,
                    chat_id,
                    data.execution_session_id,
                    name=data.name,
                ),
                status_code=201,
            )
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except Exception as e:
            logger.error("Studio skill capture failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.get("/workflows/studio/tasks/{chat_id}/work-items")
    async def workflow_studio_work_items(chat_id: int):
        try:
            from distr.core.workflow.chunk_scheduler import list_thread_work_items

            items = await asyncio.to_thread(list_thread_work_items, int(chat_id))
            return JSONResponse({"success": True, "chat_id": int(chat_id), "work_items": items})
        except Exception as e:
            logger.error("List thread WorkItems failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/telemetry")
    async def workflow_studio_telemetry(limit: int = Query(default=5000, ge=1, le=50000)):
        try:
            from distr.core.workflow.queue_metrics import snapshot

            from distr.core.perf import span as perf_span

            with perf_span("api.threads.telemetry", limit=int(limit)):
                data = await asyncio.to_thread(snapshot, limit=int(limit))
            return JSONResponse({"success": True, **data})
        except Exception as e:
            logger.error("Workflow telemetry failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/development/chats/{chat_id}/swarm")
    async def development_chat_swarm_status(chat_id: int, limit: int = 40):
        """Return live swarm state: active subagents, file leases, blackboard notes, and Laya calibration."""
        def _snapshot() -> dict:
            from distr.core.laya_calibration import calibrated_thresholds_for_project
            from distr.core.laya_runtime import get_mode as laya_get_mode
            from distr.core.trust.gate import trust_kernel_mode
            from distr.core.workflow.subagent_runtime import list_subagents
            from distr.core.workflow.swarm_runtime import SwarmBlackboard, get_global_file_leases

            subs = list_subagents(chat_id)
            leases = get_global_file_leases().active_leases(chat_id)
            with SwarmBlackboard() as board:
                messages = board.read(chat_id, limit=max(1, min(200, int(limit))))

            project_key = ""
            try:
                from distr.core.db import Chat, get_session
                from distr.core.workflow.development_threads import development_thread_metadata

                with get_session() as db:
                    chat = db.get(Chat, int(chat_id))
                    if chat is not None:
                        meta = development_thread_metadata(chat)
                        project_key = str(meta.get("project_name") or meta.get("project_id") or "").strip()
            except Exception:
                project_key = ""

            calibration = (
                calibrated_thresholds_for_project(project_key)
                if project_key
                else {"calibration_state": "baseline", "trust_profile": {}}
            )
            return {
                "success": True,
                "chat_id": int(chat_id),
                "laya_mode": laya_get_mode(),
                "trust_kernel_mode": trust_kernel_mode(),
                "subagents": subs,
                "active_leases": leases,
                "blackboard": messages,
                "calibration": calibration,
            }

        try:
            payload = await asyncio.to_thread(_snapshot)
            return JSONResponse(payload)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Development swarm status failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/development/projects/{project_id}/relay-scorecard")
    async def development_project_relay_scorecard(project_id: str, window: int = 100, limit: int = 20):
        """Return Relay Engine cost-per-verified-ticket scorecard, savings, and Laya calibration."""
        def _load() -> dict:
            from distr.core.trust.relay_ledger import RelayCostLedger

            project_key = str(project_id or "").strip()
            if project_key.isdigit():
                try:
                    from distr.core.db import get_session
                    from distr.core.db.projects import Project

                    with get_session() as db:
                        proj = db.get(Project, int(project_key))
                        if proj is not None and getattr(proj, "name", None):
                            project_key = str(proj.name).strip()
                except Exception:
                    pass

            with RelayCostLedger() as ledger:
                scorecard = ledger.project_scorecard(project_key, window=max(1, min(1000, int(window))))
                recent = ledger.recent_runs(project_key, limit=max(1, min(100, int(limit))))

            return {
                "success": True,
                "project_id": str(project_id),
                "project_key": project_key.lower(),
                "scorecard": scorecard,
                "recent_runs": recent,
            }

        try:
            payload = await asyncio.to_thread(_load)
            return JSONResponse(payload)
        except Exception as e:
            logger.error("Development relay scorecard failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/tasks/{chat_id}/subagents")
    async def workflow_studio_list_subagents(chat_id: int):
        try:
            from distr.core.workflow.subagent_runtime import list_subagents

            subs = await asyncio.to_thread(list_subagents, chat_id)
            return JSONResponse({"success": True, "chat_id": int(chat_id), "subagents": subs})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("List thread subagents failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/tasks/{chat_id}/subagents/{subagent_id}")
    async def workflow_studio_get_subagent(chat_id: int, subagent_id: str):
        try:
            from distr.core.workflow.subagent_runtime import get_subagent

            sub = await asyncio.to_thread(get_subagent, chat_id, subagent_id)
            return JSONResponse({"success": True, "chat_id": int(chat_id), "subagent": sub})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Get thread subagent failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.post("/workflows/studio/tasks/{chat_id}/subagents")
    async def workflow_studio_spawn_subagent(chat_id: int, payload: dict):
        try:
            from distr.core.workflow.subagent_runtime import SubagentCapacityError, spawn_subagent

            role = str(payload.get("role") or "").strip()[:120]
            task = str(payload.get("task") or "").strip()[:4000]
            if not role:
                return JSONResponse({"detail": "role is required"}, status_code=422)
            created, subs = await asyncio.to_thread(
                spawn_subagent,
                chat_id,
                role=role,
                task=task,
                complexity=str(payload.get("complexity") or "auto"),
                read_only=bool(payload.get("read_only", False)),
                workspace_mode=str(payload.get("workspace_mode") or "auto"),
                backend=str(payload.get("backend") or ""),
                model_name=str(payload.get("model_name") or payload.get("model") or ""),
            )
            return JSONResponse(
                {"success": True, "subagent": created, "subagents": subs},
                status_code=201,
            )
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except SubagentCapacityError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception as e:
            logger.error("Spawn thread subagent failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.patch("/workflows/studio/tasks/{chat_id}/subagents/{subagent_id}")
    async def workflow_studio_update_subagent(chat_id: int, subagent_id: str, payload: dict):
        try:
            from distr.core.workflow.subagent_runtime import (
                list_subagents,
                message_subagent,
                update_subagent_metadata,
            )

            guidance = str(payload.get("guidance") or payload.get("message") or "").strip()
            if guidance:
                delivery = await asyncio.to_thread(message_subagent, chat_id, subagent_id, guidance)
                subs = await asyncio.to_thread(list_subagents, chat_id)
                return JSONResponse({"success": bool(delivery.get("accepted")), **delivery, "subagents": subs})

            updated, subs = await asyncio.to_thread(
                update_subagent_metadata,
                chat_id,
                subagent_id,
                status=payload.get("status"),
                summary=payload.get("summary"),
            )
            return JSONResponse({"success": True, "subagent": updated, "subagents": subs})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception as e:
            logger.error("Update thread subagent failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.delete("/workflows/studio/tasks/{chat_id}/subagents/{subagent_id}")
    async def workflow_studio_delete_subagent(chat_id: int, subagent_id: str):
        try:
            from distr.core.workflow.subagent_runtime import delete_subagent

            subs = await asyncio.to_thread(delete_subagent, chat_id, subagent_id)
            return JSONResponse({"success": True, "subagents": subs})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Delete thread subagent failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/tasks/{chat_id}/steps")
    async def workflow_studio_get_thread_steps(chat_id: int):
        try:
            from distr.core.turn_runtime.thread_steps import load_thread_steps

            steps = await asyncio.to_thread(load_thread_steps, int(chat_id))
            return JSONResponse({"success": True, "chat_id": int(chat_id), "steps": steps})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Get thread steps failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.put("/workflows/studio/tasks/{chat_id}/steps")
    async def workflow_studio_put_thread_steps(chat_id: int, payload: dict):
        try:
            from distr.core.turn_runtime.thread_steps import save_thread_steps

            raw_steps = payload.get("steps") if isinstance(payload, dict) else None
            if not isinstance(raw_steps, list):
                return JSONResponse({"detail": "steps list is required"}, status_code=422)
            saved = await asyncio.to_thread(save_thread_steps, int(chat_id), raw_steps, broadcast=True)
            return JSONResponse({"success": True, "chat_id": int(chat_id), "steps": saved})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except Exception as e:
            logger.error("Put thread steps failed: %s", e, exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/search")
    def workflow_studio_deep_search(
        q: str = Query(..., min_length=2, max_length=120),
        limit: int = Query(12, ge=1, le=30),
    ):
        """Fast threadpool-executed deep search across threads, messages, tickets, and automations."""
        from sqlalchemy import text as sa_text
        from distr.core.db import get_session

        needle = f"%{q.strip()}%"
        q_lower = q.strip().lower()
        results = []
        seen_threads = set()

        def _snippet(raw_text: str) -> str:
            clean = " ".join(str(raw_text or "").split())
            if not clean:
                return ""
            idx = clean.lower().find(q_lower)
            if idx < 0:
                return clean[:90]
            start = max(0, idx - 24)
            end = min(len(clean), idx + len(q_lower) + 56)
            prefix = "..." if start > 0 else ""
            suffix = "..." if end < len(clean) else ""
            return f"{prefix}{clean[start:end]}{suffix}"

        with get_session() as session:
            # 1. Search threads & message bodies (resolve child messages to root chat)
            rows = session.execute(
                sa_text("""
                    SELECT
                        COALESCE(c.parent_id, c.id) AS root_id,
                        COALESCE(p.title, c.title, '') AS title,
                        c.input,
                        c.response
                    FROM chats c
                    LEFT JOIN chats p ON p.id = c.parent_id
                    WHERE (c.title LIKE :needle OR c.input LIKE :needle OR c.response LIKE :needle)
                      AND COALESCE(p.is_hidden, c.is_hidden, 0) = 0
                    ORDER BY c.id DESC
                    LIMIT :lim
                """),
                {"needle": needle, "lim": limit * 2},
            ).fetchall()
            for root_id, title, inp, resp in rows:
                if not root_id or root_id in seen_threads:
                    continue
                seen_threads.add(root_id)
                match_text = inp if q_lower in str(inp or "").lower() else (resp if q_lower in str(resp or "").lower() else "")
                results.append({
                    "kind": "thread",
                    "id": int(root_id),
                    "title": (title or f"Thread #{root_id}").strip(),
                    "snippet": _snippet(match_text),
                })
                if len(results) >= limit // 2 + 2:
                    break

            # 2. Search kanban tickets
            ticket_rows = session.execute(
                sa_text("""
                    SELECT id, title, description, external_id
                    FROM kanban_tickets
                    WHERE title LIKE :needle OR description LIKE :needle OR external_id LIKE :needle
                    ORDER BY id DESC
                    LIMIT :lim
                """),
                {"needle": needle, "lim": max(4, limit // 3)},
            ).fetchall()
            for tid, ttitle, tdesc, ext_id in ticket_rows:
                results.append({
                    "kind": "ticket",
                    "id": int(tid),
                    "title": f"{ext_id + ' · ' if ext_id else ''}{(ttitle or f'Ticket #{tid}').strip()}",
                    "snippet": _snippet(tdesc or ""),
                })

            # 3. Search automations (name, description, instruction)
            auto_rows = session.execute(
                sa_text("""
                    SELECT id, name, status, instruction
                    FROM automations
                    WHERE name LIKE :needle OR description LIKE :needle OR instruction LIKE :needle
                    ORDER BY id DESC
                    LIMIT :lim
                """),
                {"needle": needle, "lim": max(4, limit // 3)},
            ).fetchall()
            for aid, aname, astatus, ainst in auto_rows:
                results.append({
                    "kind": "automation",
                    "id": int(aid),
                    "title": (aname or f"Automation #{aid}").strip(),
                    "snippet": _snippet(ainst or astatus or ""),
                })

        return JSONResponse({"results": results[:limit]})

    @router.get("/workflows/studio/calendar/time-blocks")
    def workflow_studio_calendar_time_blocks(
        start: str = Query(..., description="YYYY-MM-DD inclusive"),
        end: str = Query(..., description="YYYY-MM-DD inclusive"),
    ):
        """Fast single-query time-log blocks for the unified Calendar time-logs layer."""
        from sqlalchemy import text as sa_text
        from distr.core.db import get_session

        start_bound = f"{start.strip()[:10]} 00:00:00"
        end_bound = f"{end.strip()[:10]} 23:59:59"
        with get_session() as session:
            rows = session.execute(
                sa_text("""
                    SELECT
                        t.id,
                        t.chat_id,
                        t.started_at,
                        t.ended_at,
                        t.seconds,
                        t.source,
                        COALESCE(c.title, '') AS chat_title,
                        COALESCE(p.name, '') AS project_name
                    FROM development_time_entries t
                    LEFT JOIN chats c ON c.id = t.chat_id
                    LEFT JOIN projects p ON p.id = c.project_id
                    WHERE t.started_at >= :start_bound AND t.started_at <= :end_bound
                    ORDER BY t.started_at ASC
                    LIMIT 400
                """),
                {"start_bound": start_bound, "end_bound": end_bound},
            ).fetchall()
        blocks = []
        for row in rows:
            blocks.append({
                "id": int(row[0]),
                "chat_id": int(row[1]) if row[1] is not None else None,
                "started_at": str(row[2] or ""),
                "ended_at": str(row[3] or ""),
                "seconds": int(row[4] or 0),
                "source": str(row[5] or "manual"),
                "title": (row[6] or (f"Thread #{row[1]}" if row[1] else "Time entry")).strip(),
                "project_name": str(row[7] or "").strip(),
            })
        return JSONResponse({"blocks": blocks})

"""Planning HTTP boundary. Existing URLs remain compatible."""
from pathlib import Path

from fastapi import Depends, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
import asyncio
import logging
from distr.gui.web.security import require_internal_token_dependency
from .models import PlanBuildRequest, PlanChatActionRequest, PlanInterfaceShotRequest, PlanInterfaceLayoutRequest, PlanMemoryRequest, PlanRestoreRequest, PlanChatCreateRequest, PlanChatUpdateRequest, PlanMessageRequest, PlanFileReconcileRequest, PlanInstructionRequest, PlanItemCreateRequest, PlanItemUpdateRequest, PlanWorkspaceEnsureRequest, PlanPlaceRequest, PlanTicketsRequest

logger = logging.getLogger(__name__)


class PlanOutlineSource(BaseModel):
    content: str = Field(min_length=1, max_length=200_000)


class PlanOutlineEdit(PlanOutlineSource):
    expected_revision: int = Field(ge=1)


class FinalRenderRequest(BaseModel):
    run_id: str
    model_id: str
    prompt: str = Field(min_length=1, max_length=24000)
    reference_screens: list[str] = Field(default_factory=list, max_length=16)
    duration_s: float = Field(gt=0, le=60, allow_inf_nan=False)
    closing_frame: str | None = None
    closing_at_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    dry_run: bool = True


async def _plan_call(function, *args, **kwargs):
    try:
        return JSONResponse(await asyncio.to_thread(function, *args, **kwargs))
    except LookupError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    except Exception:
        logger.exception("Plan operation failed")
        return JSONResponse({"detail": "The planning operation failed. Your saved artifacts are retained. Check the selected model and retry."}, status_code=500)


async def _outline_call(function, *args, **kwargs):
    from distr.core.planning.service import PlanBoardScopeChanged, PlanRevisionConflict

    try:
        return JSONResponse(await asyncio.to_thread(function, *args, **kwargs))
    except LookupError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=404)
    except (PlanBoardScopeChanged, PlanRevisionConflict) as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)


def _read_scoped_plan(reader, workspace_id, board_id, project_id, *args):
    from distr.core.planning.service import validate_board_plan_read

    if board_id is not None or project_id is not None:
        validate_board_plan_read(workspace_id, board_id, project_id)
    result = reader(workspace_id, *args)
    if result is None:
        raise LookupError("Plan workspace not found.")
    if board_id is not None or project_id is not None:
        validate_board_plan_read(workspace_id, board_id, project_id)
    return result


def register_routes(router, templates):
    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/outlines",
                 dependencies=[Depends(require_internal_token_dependency)])
    async def plan_outline_create(workspace_id: int, board_id: int, project_id: int, data: PlanOutlineSource):
        from distr.core.planning.service import create_item

        return await _outline_call(
            create_item, workspace_id=workspace_id, item_type="wireframe", content_format="wire",
            content=data.content, outline_scope=(board_id, project_id),
        )

    @router.patch("/workflows/studio/plan-workspaces/{workspace_id}/outlines/{item_id}",
                  dependencies=[Depends(require_internal_token_dependency)])
    async def plan_outline_update(workspace_id: int, item_id: int, board_id: int, project_id: int, data: PlanOutlineEdit):
        from distr.core.planning.service import update_item

        def save():
            result = update_item(
                item_id, workspace_id=workspace_id, content=data.content,
                expected_revision=data.expected_revision, outline_scope=(board_id, project_id),
            )
            if result is None:
                raise LookupError("Plan item not found.")
            return result

        return await _outline_call(save)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/outlines/conformance-check",
                 dependencies=[Depends(require_internal_token_dependency)])
    async def plan_outline_conformance_check(workspace_id: int, data: PlanOutlineSource):
        from distr.core.planning.design_conformance import audit_outline_conformance

        return JSONResponse(await asyncio.to_thread(audit_outline_conformance, data.content))

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/attachments/{asset_id}/preview-info")
    async def plan_pdf_info(workspace_id: int, asset_id: int):
        from distr.core.planning.assets import pdf_preview_info
        return await _plan_call(pdf_preview_info, workspace_id, asset_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/attachments/{asset_id}/preview")
    async def plan_pdf_preview(workspace_id: int, asset_id: int, page: int = 1):
        from distr.core.planning.assets import render_pdf_page
        try:
            data = await asyncio.to_thread(render_pdf_page, workspace_id, asset_id, page)
            return Response(data, media_type="image/png", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/conversation")
    async def plan_conversation(workspace_id: int, chat_id: int | None = None,
                                board_id: int | None = None, project_id: int | None = None):
        from distr.core.planning.conversation import get_conversation
        return await _plan_call(_read_scoped_plan, get_conversation, workspace_id, board_id, project_id, chat_id)

    # Multi-chat (N3 Option A). Delete is a soft archive; stale expected_revision -> 409.
    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/chats", include_in_schema=False)
    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/conversations", summary="Plan conversations")
    async def plan_chats(workspace_id: int):
        from distr.core.planning.chats import list_chats
        from distr.core.planning.conversation import _workspace

        def run():
            _workspace(workspace_id)
            return {"chats": list_chats(workspace_id)}
        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/chats", include_in_schema=False)
    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/conversations", summary="Plan conversation create")
    async def plan_chat_create(workspace_id: int, data: PlanChatCreateRequest):
        from distr.core.planning.chats import create_chat
        return await _plan_call(create_chat, workspace_id, data.title)

    @router.patch("/workflows/studio/plan-workspaces/{workspace_id}/chats/{chat_id}", include_in_schema=False)
    @router.patch("/workflows/studio/plan-workspaces/{workspace_id}/conversations/{chat_id}", summary="Plan conversation rename")
    async def plan_chat_rename(workspace_id: int, chat_id: int, data: PlanChatUpdateRequest):
        from distr.core.planning.chats import rename_chat
        return await _plan_call(rename_chat, workspace_id, chat_id, title=data.title, expected_revision=data.expected_revision)

    # Chat memory (N2): view / switch on-off / forget (chat or project). Opt-in, local, redacted.
    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/chats/{chat_id}/memory", include_in_schema=False)
    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/conversations/{chat_id}/memory", summary="Plan conversation memory")
    async def plan_chat_memory(workspace_id: int, chat_id: int):
        from distr.core.planning.plan_memory import memory_view
        return await _plan_call(memory_view, workspace_id, chat_id)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/chats/{chat_id}/memory", include_in_schema=False)
    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/conversations/{chat_id}/memory", summary="Plan conversation memory set")
    async def plan_chat_memory_set(workspace_id: int, chat_id: int, data: PlanMemoryRequest):
        from distr.core.planning.plan_memory import set_enabled
        if data.enabled is None:
            return JSONResponse({"detail": "enabled is required."}, status_code=422)
        return await _plan_call(set_enabled, workspace_id, chat_id, bool(data.enabled))

    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/chats/{chat_id}/memory", include_in_schema=False)
    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/conversations/{chat_id}/memory", summary="Plan conversation memory forget")
    async def plan_chat_memory_forget(workspace_id: int, chat_id: int, scope: str = "chat"):
        from distr.core.planning.plan_memory import forget
        return await _plan_call(forget, workspace_id, chat_id, scope=scope)

    # Tool-card Undo (N1): restore a revision as a NEW revision; revision 0 archives an AI-created item.
    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/plan-items/{item_id}/restore")
    async def plan_item_restore(workspace_id: int, item_id: int, data: PlanRestoreRequest):
        from distr.core.planning.chat_tools import restore_revision
        from distr.core.planning.service import PlanItemTypeForbidden, PlanRevisionConflict
        try:
            result = await asyncio.to_thread(restore_revision, workspace_id, item_id,
                                             revision=data.revision, expected_revision=data.expected_revision)
            return JSONResponse(result)
        except PlanItemTypeForbidden as e:
            return JSONResponse({"detail": str(e)}, status_code=403)
        except PlanRevisionConflict as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)

    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/chats/{chat_id}", include_in_schema=False)
    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/conversations/{chat_id}", summary="Plan conversation delete")
    async def plan_chat_delete(workspace_id: int, chat_id: int):
        from distr.core.planning.chats import delete_chat
        return await _plan_call(delete_chat, workspace_id, chat_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/chats/{chat_id}/{action}", include_in_schema=False)
    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/conversations/{chat_id}/{action}", summary="Plan conversation action")
    async def plan_chat_action(workspace_id: int, chat_id: int, action: str, data: PlanChatActionRequest):
        from distr.core.planning import chats
        handler = {"archive": chats.archive_chat, "restore": chats.restore_chat,
                   "clear": chats.clear_chat, "compact": chats.compact_chat}.get(action)
        if handler is None:
            return JSONResponse({"detail": "Unknown chat action."}, status_code=404)
        return await _plan_call(handler, workspace_id, chat_id, expected_revision=data.expected_revision)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/messages")
    async def plan_message(workspace_id: int, data: PlanMessageRequest):
        from distr.core.planning.conversation import send_message
        return await _plan_call(send_message, workspace_id, **data.model_dump())

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/messages/stream")
    async def plan_message_stream(workspace_id: int, data: PlanMessageRequest, request: Request):
        """Stream the assistant reply as SSE deltas, then the finished conversation."""
        import json as json_lib
        from distr.core.planning.conversation import send_message

        queue: asyncio.Queue = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def emit(item):
            loop.call_soon_threadsafe(queue.put_nowait, item)

        def on_delta(delta: str):
            emit(("delta", delta))

        def run():
            try:
                result = send_message(workspace_id, on_delta=on_delta, **data.model_dump())
                emit(("done", result))
            except LookupError as exc:
                emit(("error", 404, str(exc)))
            except ValueError as exc:
                emit(("error", 409, str(exc)))
            except Exception:
                logger.exception("Plan stream failed")
                emit(("error", 500, "The planning operation failed. Your saved artifacts are retained. Check the selected model and retry."))

        async def events():
            worker = asyncio.create_task(asyncio.to_thread(run))
            try:
                yield "event: start\ndata: {}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=30.0)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    kind = item[0]
                    if kind == "delta":
                        yield f"event: delta\ndata: {json_lib.dumps({'text': item[1]})}\n\n"
                    elif kind == "done":
                        yield f"event: done\ndata: {json_lib.dumps(item[1], default=str)}\n\n"
                        break
                    else:
                        yield f"event: error\ndata: {json_lib.dumps({'detail': item[2], 'status': item[1]})}\n\n"
                        break
            finally:
                if not worker.done():
                    worker.cancel()
                try:
                    await worker
                except (asyncio.CancelledError, Exception):
                    pass

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/build")
    async def plan_build(workspace_id: int, data: PlanBuildRequest):
        from distr.core.planning.conversation import generate_build
        return await _plan_call(generate_build, workspace_id, **data.model_dump())

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/rebuild-interfaces")
    async def plan_rebuild_interfaces(workspace_id: int, data: PlanBuildRequest):
        from distr.core.planning.conversation import rebuild_interfaces
        return await _plan_call(rebuild_interfaces, workspace_id, **data.model_dump())

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots")
    async def plan_interface_shot_status(workspace_id: int):
        from distr.core.planning.iface_shots import interface_shot_status
        return await _plan_call(interface_shot_status, workspace_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots")
    async def plan_interface_shot_capture(workspace_id: int, data: PlanInterfaceShotRequest):
        from distr.core.planning.iface_shots import capture_interface_shot
        return await _plan_call(
            capture_interface_shot, workspace_id,
            screen_id=data.screen_id, route=data.route, lane=data.lane, force=data.force,
        )

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/rescan")
    async def plan_interface_shot_rescan(workspace_id: int):
        from distr.core.planning.iface_shots import clear_interface_shots
        return await _plan_call(clear_interface_shots, workspace_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-layout")
    async def plan_interface_layout(workspace_id: int):
        from distr.core.planning.iface_shots import interface_layout
        return await _plan_call(interface_layout, workspace_id)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/interface-layout")
    async def plan_interface_layout_save(workspace_id: int, data: PlanInterfaceLayoutRequest):
        from distr.core.planning.iface_shots import save_interface_layout
        return await _plan_call(save_interface_layout, workspace_id, nodes=data.nodes)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/stencil")
    async def plan_interface_shot_stencil(workspace_id: int, screen_id: str):
        from distr.core.planning.iface_shots import interface_shot_stencil
        return await _plan_call(interface_shot_stencil, workspace_id, screen_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}")
    async def plan_interface_shot_file(workspace_id: int, screen_id: str, thumb: bool = False, phone: bool = False, stencil: bool = False):
        from distr.core.planning.iface_shots import interface_shot_file
        try:
            path, media = await asyncio.to_thread(interface_shot_file, workspace_id, screen_id, thumb=thumb, phone=phone, stencil=stencil)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        cache = "private, max-age=86400" if thumb else "private, max-age=3600"
        return FileResponse(path, media_type=media, content_disposition_type="inline",
                            headers={"Cache-Control": cache, "X-Content-Type-Options": "nosniff"})

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/attachments")
    async def plan_attach(workspace_id: int, file: UploadFile = File(...)):
        from distr.core.planning.assets import MAX_FILE_BYTES, add_asset
        try:
            data = await file.read(MAX_FILE_BYTES + 1)
            return await _plan_call(add_asset, workspace_id, name=file.filename, data=data)
        finally:
            await file.close()

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/attachments/{asset_id}")
    async def plan_attachment(workspace_id: int, asset_id: int):
        from distr.core.planning.assets import asset_path
        try:
            path, asset = await asyncio.to_thread(asset_path, workspace_id, asset_id)
            return FileResponse(path, media_type=asset["mime_type"], filename=asset["name"],
                                content_disposition_type="inline",
                                headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'; style-src 'unsafe-inline'"})
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)

    @router.get("/workflows/studio/plan-workspaces")
    async def workflow_studio_plan_workspaces():
        from distr.core.planning.service import list_workspaces

        return JSONResponse({"items": await asyncio.to_thread(list_workspaces)})


    @router.post("/workflows/studio/plan-workspaces")
    async def workflow_studio_ensure_plan_workspace(data: PlanWorkspaceEnsureRequest):
        from distr.core.planning.service import PlanWorkspaceProjectConflict, open_project_plan

        try:
            return JSONResponse(await asyncio.to_thread(
                open_project_plan,
                board_key=data.board_key,
                board_provider=data.board_provider,
                board_name=data.board_name,
                project_id=data.project_id,
                defer_scan=True,
                start_new_plan=bool(data.start_new_plan),
            ))
        except PlanWorkspaceProjectConflict as exc:
            return JSONResponse({
                "detail": str(exc),
                "code": getattr(exc, "code", "plan_project_conflict"),
                "bound_project_id": getattr(exc, "bound_project_id", None),
                "bound_project_name": getattr(exc, "bound_project_name", ""),
                "project_id": getattr(exc, "project_id", None),
                "project_name": getattr(exc, "project_name", ""),
                "can_start_new": True,
            }, status_code=409)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=400)


    @router.get("/workflows/studio/plan-workspaces/{workspace_id}")
    async def workflow_studio_plan_workspace(workspace_id: int, board_id: int | None = None,
                                             project_id: int | None = None, include_data_model: bool = False):
        from distr.core.planning.service import get_workspace

        def read():
            workspace = _read_scoped_plan(get_workspace, workspace_id, board_id, project_id, include_data_model)
            if board_id is not None and project_id is not None:
                workspace["outline_editing"] = True
            return workspace

        return await _plan_call(read)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/scan-status")
    async def workflow_studio_plan_scan_status(workspace_id: int):
        from distr.core.planning.service import plan_scan_status

        return JSONResponse(plan_scan_status(workspace_id))

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/ticket-preview")
    async def workflow_studio_plan_ticket_preview(workspace_id: int, batch_size: int = 3):
        try:
            from distr.core.planning.service import ticket_preview
            from distr.core.planning.plan_tickets import batch_tickets_non_conflicting
            result = await asyncio.to_thread(ticket_preview, workspace_id)
            if isinstance(result, dict):
                raw_tickets = result.get("tickets") or result.get("items") or []
                result["waves"] = batch_tickets_non_conflicting(raw_tickets, batch_size=batch_size)
            return JSONResponse(result)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/blueprint")
    async def workflow_studio_plan_blueprint(workspace_id: int):
        try:
            from distr.core.planning.blueprint import plan_blueprint
            return JSONResponse(await asyncio.to_thread(plan_blueprint, workspace_id))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/ticket-preview/{route:path}")
    async def workflow_studio_plan_page_ticket_preview(workspace_id: int, route: str):
        try:
            from distr.core.planning.blueprint import page_ticket_draft
            return JSONResponse(await asyncio.to_thread(page_ticket_draft, workspace_id, "/" + route if not str(route).startswith("/") else route))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/base-theme")
    async def workflow_studio_plan_base_theme_get(workspace_id: int):
        from distr.core.planning.base_theme_store import get_base_theme
        return JSONResponse(await asyncio.to_thread(get_base_theme, workspace_id))

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/base-theme")
    async def workflow_studio_plan_base_theme_put(workspace_id: int, payload: dict):
        from distr.core.planning.base_theme_store import save_base_theme
        return JSONResponse(await asyncio.to_thread(save_base_theme, workspace_id, payload or {}))

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/waves")
    async def workflow_studio_plan_waves_get(workspace_id: int):
        from distr.core.planning.wave_runner import get_wave_plan
        plan = get_wave_plan(workspace_id)
        if not plan:
            return JSONResponse({"workspace_id": workspace_id, "waves": [], "status": "none"})
        return JSONResponse(plan)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/waves/plan")
    async def workflow_studio_plan_waves_build(workspace_id: int, payload: dict | None = None):
        try:
            from distr.core.planning.service import ticket_preview
            from distr.core.planning.wave_runner import build_wave_plan
            batch_size = int((payload or {}).get("batch_size") or 3)
            preview = await asyncio.to_thread(ticket_preview, workspace_id)
            raw_tickets = (preview or {}).get("tickets") or (preview or {}).get("items") or []
            return JSONResponse(build_wave_plan(workspace_id, raw_tickets, batch_size=batch_size))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/waves/execute")
    async def workflow_studio_plan_waves_execute(workspace_id: int, payload: dict | None = None):
        try:
            from distr.core.planning.wave_runner import dispatch_to_development_thread, execute_next_wave
            mode = str((payload or {}).get("mode") or "live").lower()
            dispatcher = None if mode == "dry_run" else (lambda ticket, route: dispatch_to_development_thread(workspace_id, ticket, route))
            return JSONResponse(await execute_next_wave(workspace_id, dispatch_ticket=dispatcher))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/build-tickets")
    async def workflow_studio_build_plan_tickets(workspace_id: int):
        try:
            from distr.core.planning.service import build_approved_tickets
            return JSONResponse(await asyncio.to_thread(build_approved_tickets, workspace_id))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/build-sitemap-tickets")
    async def workflow_studio_build_sitemap_delta_tickets(workspace_id: int, payload: dict):
        """Create Backlog tickets only for 'new' (green) and 'updating' (yellow) sitemap pages."""
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
            from distr.core.db.workflow import PlanWorkspace

            pages = payload.get("pages") if isinstance(payload, dict) else None
            if not isinstance(pages, list):
                return JSONResponse({"detail": "pages list is required"}, status_code=422)

            def _materialize():
                with get_session() as db:
                    ws = db.get(PlanWorkspace, int(workspace_id))
                    if not ws:
                        raise LookupError("Plan workspace not found.")
                    board_id = int(str(ws.board_key or "").split(":")[-1]) if ":" in str(ws.board_key or "") else None
                    board = db.get(KanbanBoard, board_id) if board_id else None
                    if not board:
                        raise ValueError("Plan workspace is not linked to a Decisions Kanban board.")
                    lanes = (
                        db.query(KanbanLane)
                        .filter(KanbanLane.board_id == board.id)
                        .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
                        .all()
                    )
                    backlog = next((l for l in lanes if "backlog" in str(l.name or "").lower()), lanes[0] if lanes else None)
                    if not backlog:
                        raise ValueError("Board has no Backlog lane.")

                    created, skipped = [], []
                    for page in pages:
                        change_state = str(page.get("changeState") or page.get("change_state") or "unchanged").lower()
                        if change_state not in {"new", "updating"}:
                            continue
                        route = str(page.get("route") or "").strip()
                        label = str(page.get("label") or route or "Page").strip()
                        ext_id = f"plan-page:{workspace_id}:{route or label}"
                        existing = (
                            db.query(KanbanTicket)
                            .filter(
                                KanbanTicket.source_provider == "plan_sitemap",
                                KanbanTicket.source_external_id == ext_id,
                                KanbanTicket.merged_into_ticket_id.is_(None),
                            )
                            .first()
                        )
                        if existing:
                            skipped.append({"id": existing.id, "title": existing.title, "route": route})
                            continue
                        prefix = "Build new page" if change_state == "new" else "Update page"
                        custom_desc = str(page.get("description") or "").strip()
                        default_desc = f"Change state: {change_state}\nRoute: {route}\nGenerated from Planning sitemap delta."
                        ticket = KanbanTicket(
                            lane_id=backlog.id,
                            linked_project_id=ws.project_id or board.default_project_id,
                            title=f"{prefix}: {label}"[:200],
                            description=(custom_desc or default_desc)[:12000],
                            source_provider="plan_sitemap",
                            source_external_id=ext_id,
                        )
                        db.add(ticket)
                        db.flush()
                        created.append({"id": ticket.id, "title": ticket.title, "route": route, "change_state": change_state})
                    db.commit()
                    return {"success": True, "created": created, "skipped": skipped, "backlog_lane_id": backlog.id}

            return JSONResponse(await asyncio.to_thread(_materialize))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.get("/workflows/studio/boards/{board_id}/watchdog/status")
    async def workflow_studio_board_watchdog_status(board_id: int, max_concurrent: int = 3):
        try:
            from distr.core.kanban.project_watchdog import watchdog_status

            return JSONResponse(await asyncio.to_thread(watchdog_status, board_id, max_concurrent))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.post("/workflows/studio/boards/{board_id}/watchdog/tick")
    async def workflow_studio_board_watchdog_tick(board_id: int, max_concurrent: int = 3):
        try:
            from distr.core.kanban.project_watchdog import watchdog_tick

            return JSONResponse(await asyncio.to_thread(watchdog_tick, board_id, max_concurrent))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.post("/workflows/studio/boards/{board_id}/lanes/{lane_id}/archive-all")
    async def workflow_studio_board_lane_archive_all(board_id: int, lane_id: int):
        """Archive all non-archived tickets in the given lane (e.g. Complete/Done)."""
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanLane, KanbanTicket

            def _archive():
                with get_session() as db:
                    lane = db.get(KanbanLane, int(lane_id))
                    if not lane or int(lane.board_id) != int(board_id):
                        raise LookupError("Lane not found on board.")
                    rows = (
                        db.query(KanbanTicket)
                        .filter(
                            KanbanTicket.lane_id == int(lane_id),
                            KanbanTicket.merged_into_ticket_id.is_(None),
                        )
                        .all()
                    )
                    count = 0
                    for ticket in rows:
                        if not getattr(ticket, "archived", False):
                            ticket.archived = True
                            count += 1
                    db.commit()
                    return {"success": True, "board_id": int(board_id), "lane_id": int(lane_id), "archived_count": count}

            return JSONResponse(await asyncio.to_thread(_archive))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    def _workspace_project_root(workspace_id: int):
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.db.workflow import PlanWorkspace

        with get_session() as db:
            ws = db.get(PlanWorkspace, int(workspace_id))
            if not ws:
                raise LookupError("Plan workspace not found.")
            proj = db.get(Project, ws.project_id) if ws.project_id else None
            root = getattr(proj, "local_path", None) or getattr(proj, "path", None) or getattr(proj, "root_path", None)
            if not root:
                raise ValueError("Plan workspace has no linked project folder path.")
            board_id = int(str(ws.board_key or "").split(":")[-1]) if ":" in str(ws.board_key or "") else None
            return str(root), board_id, ws.project_id

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/folder/sitemap")
    async def workflow_studio_folder_read_sitemap(workspace_id: int):
        try:
            from distr.core.planning.folder_store import read_folder_plan

            def _run():
                root, _, _ = _workspace_project_root(workspace_id)
                return read_folder_plan(root)

            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/folder/fetch-sitemap")
    async def workflow_studio_folder_fetch_sitemap(workspace_id: int):
        try:
            from distr.core.planning.folder_store import fetch_and_write_sitemap

            def _run():
                root, _, _ = _workspace_project_root(workspace_id)
                return fetch_and_write_sitemap(root)

            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/folder/sitemap")
    async def workflow_studio_folder_clear_sitemap(workspace_id: int):
        try:
            from distr.core.planning.folder_store import clear_folder_sitemap

            def _run():
                root, _, _ = _workspace_project_root(workspace_id)
                return clear_folder_sitemap(root)

            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/folder/build-tickets")
    async def workflow_studio_folder_build_tickets(workspace_id: int, payload: dict | None = None):
        try:
            from distr.core.planning.folder_store import write_markdown_tickets

            pages = payload.get("pages") if isinstance(payload, dict) else None

            def _run():
                root, _, _ = _workspace_project_root(workspace_id)
                return write_markdown_tickets(root, pages=pages)

            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/folder/import-tickets")
    async def workflow_studio_folder_import_tickets(workspace_id: int):
        try:
            from distr.core.planning.folder_store import import_markdown_tickets_to_board

            def _run():
                root, board_id, project_id = _workspace_project_root(workspace_id)
                if not board_id:
                    raise ValueError("Plan workspace is not linked to a Kanban board.")
                return import_markdown_tickets_to_board(root, board_id=board_id, project_id=project_id)

            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)


    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/items")
    async def workflow_studio_create_plan_item(workspace_id: int, data: PlanItemCreateRequest):
        try:
            from distr.core.planning.service import create_item

            return JSONResponse(await asyncio.to_thread(
                create_item,
                workspace_id=workspace_id,
                item_type=data.item_type,
                title=data.title,
                content=data.content,
                content_format=data.content_format,
            ))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)


    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/scan")
    async def workflow_studio_scan_plan_workspace(workspace_id: int):
        try:
            from distr.core.planning.service import materialize_project_scan

            return JSONResponse(
                await asyncio.to_thread(
                    materialize_project_scan,
                    workspace_id,
                    force=True,
                    instruction="Scan project",
                )
            )
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/requirements-pack")
    async def workflow_studio_plan_requirements_pack(workspace_id: int):
        def read(wid):
            from distr.core.planning.requirements_pack import PACK_TYPE, PROPOSED_PATH, ledger_from_items
            from distr.core.planning.service import get_workspace

            detail = get_workspace(wid)
            if detail is None:
                raise LookupError("Plan workspace not found.")
            items = detail.get("items") or []
            pack = next((item for item in items if item.get("item_type") == PACK_TYPE), None)
            return {"item": pack, "ledger": ledger_from_items(items), "proposed_path": PROPOSED_PATH, "written_to_repo": False}

        return await _plan_call(read, workspace_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/requirements-pack")
    async def workflow_studio_plan_requirements_pack_generate(workspace_id: int, request: Request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        from distr.core.planning.requirements_pack import generate_requirements_pack

        new_instructions = str(body.get("new_instructions") or "") if isinstance(body, dict) else ""
        return await _plan_call(generate_requirements_pack, workspace_id, new_instructions=new_instructions)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/instructions")
    async def workflow_studio_plan_instruction(workspace_id: int, data: PlanInstructionRequest):
        try:
            from distr.core.planning.service import apply_instruction

            return JSONResponse(await asyncio.to_thread(
                apply_instruction,
                workspace_id,
                instruction=data.instruction,
                item_id=data.item_id,
            ))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=409)


    @router.patch("/workflows/studio/plan-items/{item_id}")
    async def workflow_studio_update_plan_item(item_id: int, data: PlanItemUpdateRequest):
        try:
            from distr.core.planning.service import update_item

            item = await asyncio.to_thread(
                update_item,
                item_id,
                title=data.title,
                content=data.content,
                status=data.status,
                expected_revision=data.expected_revision,
            )
            if item is None:
                return JSONResponse({"detail": "Plan item not found."}, status_code=404)
            return JSONResponse(item)
        except ValueError as e:
            from distr.core.planning.service import PlanRevisionConflict
            # 409 only for a stale expected_revision; invalid content/status is a 422.
            return JSONResponse({"detail": str(e)}, status_code=409 if isinstance(e, PlanRevisionConflict) else 422)


    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/plan-items/{item_id}")
    async def workflow_studio_archive_plan_item(workspace_id: int, item_id: int, expected_revision: int | None = None):
        """Delete a user document from the plan: archived (history and moved file kept), never other types."""
        from distr.core.planning.service import PlanItemTypeForbidden, PlanRevisionConflict, archive_item

        if expected_revision is None:
            return JSONResponse({"detail": "expected_revision is required."}, status_code=422)
        try:
            return JSONResponse(await asyncio.to_thread(archive_item, workspace_id, item_id, expected_revision=expected_revision))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except PlanItemTypeForbidden as e:
            return JSONResponse({"detail": str(e)}, status_code=403)
        except PlanRevisionConflict as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except OSError:
            logger.exception("Plan item archive failed")
            return JSONResponse({"detail": "The document could not be archived. Nothing was removed."}, status_code=500)


    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/db-links/discover")
    async def workflow_studio_plan_db_discover(workspace_id: int):
        """Read-only: which local Postgres / MySQL servers are listening (no credentials, no queries)."""
        from distr.core.planning import db_discovery
        from distr.core.planning.service import workspace_exists

        def run():
            if not workspace_exists(workspace_id):
                raise LookupError("Plan workspace not found.")
            return db_discovery.discover()

        try:
            return JSONResponse(await asyncio.to_thread(run))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)


    # ---- Plan DB links (N5 phase 2): CRUD + secret. Bodies are parsed by hand so validation errors
    # can never echo a submitted value (FastAPI's 422 "input" would); no connection or introspection here.
    async def _db_link_call(function, *args, status=200):
        from distr.core.planning.db_links import LinkConflict
        try:
            return JSONResponse(await asyncio.to_thread(function, *args), status_code=status)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except LinkConflict as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception:
            logger.exception("Plan DB link operation failed")
            return JSONResponse({"detail": "The database link operation failed. Nothing was changed."}, status_code=500)

    async def _json_body(request):
        try:
            data = await request.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/db-links")
    async def workflow_studio_plan_db_links(workspace_id: int):
        from distr.core.planning.db_links import list_links
        return await _db_link_call(list_links, workspace_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/db-links")
    async def workflow_studio_plan_db_link_create(workspace_id: int, request: Request):
        from distr.core.planning.db_links import create_link
        data = await _json_body(request)
        if data is None:
            return JSONResponse({"detail": "Send the link as a JSON object."}, status_code=400)
        return await _db_link_call(create_link, workspace_id, data, status=201)

    @router.patch("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}")
    async def workflow_studio_plan_db_link_update(workspace_id: int, link_id: int, request: Request):
        from distr.core.planning.db_links import update_link
        data = await _json_body(request)
        if data is None:
            return JSONResponse({"detail": "Send the changes as a JSON object."}, status_code=400)
        return await _db_link_call(update_link, workspace_id, link_id, data)

    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}")
    async def workflow_studio_plan_db_link_archive(workspace_id: int, link_id: int):
        from distr.core.planning.db_links import archive_link
        return await _db_link_call(archive_link, workspace_id, link_id)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/secret")
    async def workflow_studio_plan_db_link_secret(workspace_id: int, link_id: int, request: Request):
        from distr.core.planning.db_links import set_secret
        data = await _json_body(request)
        if data is None or set(data) != {"secret"}:
            return JSONResponse({"detail": 'Send {"secret": "..."} only.'}, status_code=400)
        return await _db_link_call(set_secret, workspace_id, link_id, data["secret"])


    # ---- Plan DB links (N5 phase 3): connection test + read-only catalog introspection. Failures carry a
    # stable code and a fixed message (never driver text, the secret or a connection string).
    async def _db_introspect_call(function, *args, **kwargs):
        from distr.core.planning.db_introspect import IntrospectError
        try:
            return JSONResponse(await asyncio.to_thread(function, *args, **kwargs))
        except IntrospectError as e:
            return JSONResponse({"ok": False, "code": e.code, "detail": str(e)}, status_code=e.http_status)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception:
            logger.exception("Plan DB link introspection failed")
            return JSONResponse({"ok": False, "code": "failed", "detail": "Reading the database schema failed."}, status_code=500)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/test")
    async def workflow_studio_plan_db_link_test(workspace_id: int, link_id: int):
        from distr.core.planning.db_introspect import test_link
        return await _db_introspect_call(test_link, workspace_id, link_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/introspect")
    async def workflow_studio_plan_db_link_introspect(workspace_id: int, link_id: int, request: Request):
        from distr.core.planning.db_introspect import MAX_TABLES, introspect_link
        raw = await request.body()
        data = {} if not raw.strip() else await _json_body(request)
        if data is None or set(data) - {"filter", "limit"}:
            return JSONResponse({"detail": 'Send {"filter": "...", "limit": 300} or an empty body.'}, status_code=400)
        return await _db_introspect_call(introspect_link, workspace_id, link_id,
                                         table_filter=data.get("filter", ""), limit=data.get("limit", MAX_TABLES))

    # ---- Plan DB links (N5 phase 4): snapshot cache, ERD diff and explicit apply. The snapshot holds
    # catalog structure only; diff is read-only; apply is per selected table and revision-checked.
    async def _db_erd_call(function, *args, **kwargs):
        from distr.core.planning.db_introspect import IntrospectError
        from distr.core.planning.service import PlanRevisionConflict
        try:
            return JSONResponse(await asyncio.to_thread(function, *args, **kwargs))
        except IntrospectError as e:
            return JSONResponse({"ok": False, "code": e.code, "detail": str(e)}, status_code=e.http_status)
        except PlanRevisionConflict as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception:
            logger.exception("Plan DB link schema operation failed")
            return JSONResponse({"ok": False, "code": "failed", "detail": "The schema operation failed. Nothing was changed."}, status_code=500)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/snapshot")
    async def workflow_studio_plan_db_link_snapshot_refresh(workspace_id: int, link_id: int, request: Request):
        from distr.core.planning.db_erd import refresh_snapshot
        raw = await request.body()
        data = {} if not raw.strip() else await _json_body(request)
        if data is None or set(data) - {"filter"}:
            return JSONResponse({"detail": 'Send {"filter": "..."} or an empty body.'}, status_code=400)
        return await _db_erd_call(refresh_snapshot, workspace_id, link_id, table_filter=data.get("filter", ""))

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/snapshot")
    async def workflow_studio_plan_db_link_snapshot(workspace_id: int, link_id: int):
        from distr.core.planning.db_erd import read_snapshot
        return await _db_erd_call(read_snapshot, workspace_id, link_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/diff")
    async def workflow_studio_plan_db_link_diff(workspace_id: int, link_id: int, item_id: int | None = None):
        from distr.core.planning.db_erd import diff_link
        return await _db_erd_call(diff_link, workspace_id, link_id, item_id=item_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/apply")
    async def workflow_studio_plan_db_link_apply(workspace_id: int, link_id: int, request: Request):
        from distr.core.planning.db_erd import apply_link
        data = await _json_body(request)
        if data is None or "tables" not in data or set(data) - {"tables", "item_id", "expected_revision"}:
            return JSONResponse({"detail": 'Send {"tables": [...], "item_id": null, "expected_revision": null}.'}, status_code=400)
        return await _db_erd_call(apply_link, workspace_id, link_id, tables=data["tables"],
                                  item_id=data.get("item_id"), expected_revision=data.get("expected_revision"))

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/columns")
    async def workflow_studio_plan_db_link_add_column(workspace_id: int, link_id: int, request: Request):
        from distr.core.planning.db_erd import add_linked_column
        data = await _json_body(request)
        if data is None or set(data) != {"schema", "table", "column", "field_type"}:
            return JSONResponse({"detail": 'Send {"schema", "table", "column", "field_type"}.'}, status_code=400)
        return await _db_erd_call(add_linked_column, workspace_id, link_id, data["schema"], data["table"], data["column"], data["field_type"])

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/db-links/{link_id}/rows")
    async def workflow_studio_plan_db_link_rows(workspace_id: int, link_id: int, schema: str, table: str, page: int = 1, page_size: int = 50):
        from distr.core.planning.db_erd import read_linked_rows
        return await _db_erd_call(read_linked_rows, workspace_id, link_id, schema, table, page=page, page_size=page_size)

    @router.get("/workflows/studio/plan-items/{item_id}/revisions")
    async def workflow_studio_plan_item_revisions(item_id: int):
        from distr.core.planning.service import list_revisions

        return JSONResponse({"items": await asyncio.to_thread(list_revisions, item_id)})



    @router.get("/workflows/studio/plan-items/{item_id}/file-review")
    async def review_plan_file(item_id: int):
        from distr.core.planning.service import review_file
        try:
            return JSONResponse(await asyncio.to_thread(review_file, item_id))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except (ValueError, OSError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)

    @router.post("/workflows/studio/plan-items/{item_id}/file-review")
    async def reconcile_plan_file(item_id: int, data: PlanFileReconcileRequest):
        from distr.core.planning.service import reconcile_file
        try:
            return JSONResponse(await asyncio.to_thread(reconcile_file, item_id, expected_revision=data.expected_revision, file_hash=data.file_hash, action=data.action))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except (ValueError, OSError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/library")
    async def plan_workspace_library(workspace_id: int, screen: str = "", kind: str = "", tag: str = ""):
        """The side panel's library, for the screen the operator is on.

        sitemap / flow -> page templates; inside a page -> widgets. Contents are
        screen-aware, and an entry scoped to another product is not offered here.
        """
        from distr.core.planning import library

        def _load() -> dict:
            product = ""
            try:
                from distr.core.planning.service import get_workspace

                ws = get_workspace(workspace_id) or {}
                product = str(ws.get("board_key") or ws.get("board_name") or "").strip().lower()
            except Exception:
                logger.debug("plan library: could not resolve the workspace product", exc_info=True)

            if kind:
                items = library.entries(kind=kind, product=product or None, tag=tag or None)
            else:
                items = library.panel_entries(screen or "page", product=product or None, tag=tag or None)
            return {
                "screen": (screen or "page").strip().lower(),
                "product": product,
                "entries": [entry.as_dict() for entry in items],
            }

        return JSONResponse(await asyncio.to_thread(_load))

    def _workspace_plan_root(workspace_id: int) -> str:
        """The workspace's planning folder - where a plan is persisted and read."""
        from distr.core.planning.service import get_workspace

        workspace = get_workspace(workspace_id) or {}
        return str(workspace.get("root_path") or "").strip()

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/plan")
    async def get_workspace_plan(workspace_id: int):
        """The plan as the canvas holds it: the workspace's flows wire, page by page."""
        from distr.core.planning import plan_store

        def _load() -> dict:
            root = _workspace_plan_root(workspace_id)
            pages = plan_store.list_pages(workspace_id)
            item = plan_store._flows_item(workspace_id) or {}
            try:
                from distr.core.planning import base_template

                base = base_template.load()
                base_css, base_name = base_template.to_css(base), base.name
            except Exception:
                base_css, base_name = "", ""
            return {
                "root": root,
                "pages": pages,
                "count": len(pages),
                "routes": [p.get("route") for p in pages if p.get("route")],
                "wire": str(item.get("content") or ""),
                "baseCss": base_css,
                "baseName": base_name,
                "tickets": plan_store.load_tickets_index(root) if root else "",
            }

        return JSONResponse(await asyncio.to_thread(_load))

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/plan/place")
    async def place_plan_entry(workspace_id: int, data: PlanPlaceRequest):
        """Drop a library entry into the plan, then persist it.

        A page template creates a page in the plan's flows wire; anything else is
        added into the named page's screen. The plan IS the workspace's plan items,
        so the canvas sees the change without a second model to reconcile.
        """
        from distr.core.planning import library, plan_store

        def _place() -> dict:
            entry = library.get(data.entry)
            if entry is None:
                return {"placed": False, "error": f"{data.entry!r} is not in the library"}
            if entry.kind == "page-template" and not (data.page or "").strip():
                result = plan_store.place_page(workspace_id, entry, title=data.title)
            else:
                result = plan_store.place_widget(workspace_id, data.page or data.title, entry)
            if not result.get("placed"):
                return result
            try:
                from distr.core.planning import base_template

                base = base_template.load()
                result["baseCss"] = base_template.to_css(base)
            except Exception:
                result["baseCss"] = ""
            result["entry"] = entry.as_dict()
            result["pages"] = plan_store.list_pages(workspace_id)
            return result

        return JSONResponse(await asyncio.to_thread(_place))

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/plan/tickets")
    async def build_plan_tickets(workspace_id: int, data: PlanTicketsRequest):
        """Build component-level tickets from the plan and write them into it.

        Tickets belong in the PROJECT'S planning folder, never in downloads.
        """
        from distr.core.planning import plan_store, plan_tickets

        def _build() -> dict:
            root = _workspace_plan_root(workspace_id)
            if not root:
                return {"built": False, "error": "no planning folder for this workspace"}
            pages = plan_store.list_pages(workspace_id)
            tickets = plan_tickets.tickets_for_pages(pages, current=data.current, changed=data.changed or [])
            saved = plan_store.save_tickets(root, tickets, heading=data.heading or "Plan tickets")
            return {
                "built": bool(saved.get("saved")),
                "error": "" if saved.get("saved") else str(saved.get("error") or "write failed"),
                "tickets": tickets,
                "count": len(tickets),
                "dir": str(saved.get("dir") or ""),
                "pages": saved.get("pages") or [],
            }

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/project-files")
    async def workflow_studio_plan_project_files(workspace_id: int, scope: str = "planning"):
        """List readable documents (.md, .pdf, .docx, .txt, .json) in the project's .planning/ or root."""
        from pathlib import Path
        from distr.core.planning.iface_shots import _workspace_dirs

        ALLOWED_EXTS = {".md", ".markdown", ".pdf", ".docx", ".txt", ".json", ".wire"}
        SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", "dist", "build", ".next"}

        def _list():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                return {"scope": scope, "root": "", "files": []}
            base = Path(folder).resolve()
            if not base.is_dir():
                return {"scope": scope, "root": str(base), "files": []}
            # Prefer .planning/ or planning/ when scope == "planning"
            scan_root = base
            resolved_scope = scope
            if scope == "planning":
                for cand in (root_path, ".planning", "planning", ".decisions"):
                    if cand and (base / cand).is_dir():
                        scan_root = (base / cand).resolve()
                        break
                else:
                    resolved_scope = "root"
            files = []
            stack = [scan_root]
            while stack and len(files) < 200:
                cur = stack.pop()
                try:
                    entries = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
                except OSError:
                    continue
                for entry in entries:
                    if entry.is_dir():
                        if entry.name not in SKIP_DIRS and len(entry.relative_to(base).parts) <= 4:
                            stack.append(entry)
                    elif entry.is_file() and entry.suffix.lower() in ALLOWED_EXTS:
                        rel = entry.relative_to(base).as_posix()
                        files.append({
                            "path": rel,
                            "name": entry.name,
                            "ext": entry.suffix.lower().lstrip("."),
                            "folder": entry.parent.relative_to(base).as_posix() if entry.parent != base else ".",
                            "size": entry.stat().st_size,
                        })
                        if len(files) >= 200:
                            break
            files.sort(key=lambda f: (f["folder"], f["name"].lower()))
            return {"scope": resolved_scope, "root": scan_root.relative_to(base).as_posix() if scan_root != base else ".", "files": files}

        try:
            return JSONResponse(await asyncio.to_thread(_list))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/project-file")
    async def workflow_studio_plan_project_file(workspace_id: int, path: str = ""):
        """Read a project document (.md, .txt, .json, .docx, or stream .pdf) safely inside project root."""
        import xml.etree.ElementTree as ET
        import zipfile
        from pathlib import Path
        from fastapi.responses import FileResponse
        from distr.core.planning.iface_shots import _workspace_dirs

        def _resolve():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Project folder is not configured.")
            base = Path(folder).resolve()
            target = (base / str(path or "").lstrip("/")).resolve()
            if not target.is_relative_to(base) or not target.is_file():
                raise LookupError("File not found in project.")
            return target

        try:
            target = await asyncio.to_thread(_resolve)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

        ext = target.suffix.lower()
        if ext == ".pdf":
            return FileResponse(target, media_type="application/pdf")
        if ext == ".docx":
            def _read_docx():
                with zipfile.ZipFile(target) as zf:
                    xml_bytes = zf.read("word/document.xml")
                tree = ET.fromstring(xml_bytes)
                ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
                paras = []
                for p in tree.findall(".//w:p", ns):
                    txt = "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                    if txt:
                        paras.append(txt)
                return "\n\n".join(paras)
            try:
                text = await asyncio.to_thread(_read_docx)
                return JSONResponse({"kind": "docx", "path": path, "name": target.name, "text": text})
            except Exception as e:
                return JSONResponse({"detail": f"Could not read DOCX: {e}"}, status_code=422)
        text = await asyncio.to_thread(lambda: target.read_text(encoding="utf-8", errors="replace")[:512_000])
        return JSONResponse({"kind": "markdown" if ext in (".md", ".markdown") else "text", "path": path, "name": target.name, "text": text})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/setup")
    async def workflow_studio_plan_setup_get(workspace_id: int):
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.stencil_ops import load_plan_setup

        def _get():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                return load_plan_setup("")
            return load_plan_setup(_planning_dir(folder, root_path))

        try:
            return JSONResponse(await asyncio.to_thread(_get))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/setup")
    async def workflow_studio_plan_setup_put(workspace_id: int, payload: dict):
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.stencil_ops import save_plan_setup

        def _put():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise ValueError("Workspace has no project folder configured.")
            return save_plan_setup(_planning_dir(folder, root_path), payload or {})

        try:
            return JSONResponse(await asyncio.to_thread(_put))
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404 if isinstance(e, LookupError) else 422)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/scaffold-docs")
    async def workflow_studio_plan_scaffold_docs(workspace_id: int, payload: dict | None = None):
        """Create missing starter documents in the project's planning folder based on plan_type."""
        from pathlib import Path
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.stencil_ops import load_plan_setup

        def _scaffold():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise ValueError("Workspace has no project folder configured.")
            pdir = _planning_dir(folder, root_path)
            pdir.mkdir(parents=True, exist_ok=True)
            setup = load_plan_setup(pdir)
            ptype = (payload or {}).get("plan_type") or setup.get("plan_type") or "website"
            templates = (
                {
                    "PRODUCTION_BIBLE.md": "# Production Bible & Global Asset Vault\n\n- **Default `.blend`:** `media/master.blend`\n- **Master Audio:** `media/audio.mp3`\n- **Palette & Grade:**\n- **Canonical Character / Prop Locks:**\n",
                    "STORYBOARD.md": "# Storyboard Sequence\n\n- **S01 (0.0s-2.0s):** Opening shot\n",
                    "SHOT_SPEC.md": "# Shot Continuity & Direction Spec (FRAC)\n\n### FR-001 · S01 Opening\n- **Route:** `/shot/01-opening`\n- **Acceptance Criteria:**\n  - Smooth 1.0x realtime timing.\n",
                }
                if ptype == "video"
                else {
                    "AGENTS.md": "# Project Agent Entry\n\nRead `.planning/BRIEF.md`, `.planning/PRD.md`, and `.planning/FRAC.md` before modifying code.\n",
                    "BRIEF.md": "# Outcome Brief\n\n## Goal\n\n## Users & Scope\n",
                    "PRD.md": "# Product Requirements Document (PRD)\n\n## Core Flows\n\n## Non-Goals\n",
                    "FRAC.md": "# Functional Requirements & Acceptance Criteria (FRAC)\n\n### FR-001 · Core Flow\n- **Route:** `/`\n- **Acceptance Criteria:**\n  - Given a user visits `/`, then the core screen renders without errors.\n",
                }
            )
            created, skipped = [], []
            for fname, body in templates.items():
                target = pdir / fname
                if target.exists():
                    skipped.append(fname)
                else:
                    target.write_text(body, encoding="utf-8")
                    created.append(fname)
            return {"plan_type": ptype, "dir": str(pdir), "created": created, "skipped": skipped}

        try:
            return JSONResponse(await asyncio.to_thread(_scaffold))
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404 if isinstance(e, LookupError) else 422)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/frame-models")
    async def workflow_studio_plan_frame_models(workspace_id: int):
        """Return available image generation models sorted cheapest-first with per-frame cost estimates."""
        from distr.core.planning.frame_regen import list_frame_models

        return JSONResponse({"models": await asyncio.to_thread(list_frame_models)})

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/regenerate-frame")
    async def workflow_studio_plan_regenerate_frame(workspace_id: int, payload: dict):
        """Estimate cost (dry_run=true) or regenerate a storyboard keyframe with board-wide consistency notes."""
        from distr.core.planning.frame_regen import regenerate_frame
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.stencil_ops import ASSET_SLOTS, load_plan_setup, save_plan_setup
        import time

        def _run():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise ValueError("Workspace has no project folder configured.")
            pdir = _planning_dir(folder, root_path)
            body = payload or {}
            consistency = str(body.get("board_consistency") or "")
            # Setup > Assets: an image slot (character sheets, palette) is generated through the same cheapest-first
            # catalog and cost preview, saved as asset_<slot>.png beside the storyboard frames.
            slot = next((s for s in ASSET_SLOTS if s["id"] == body.get("asset_slot")), None)
            if body.get("asset_slot") and (not slot or slot["kind"] != "image"):
                raise ValueError("Only image asset slots can be generated.")
            subject = f"PRODUCTION ASSET" if slot else "STORYBOARD KEYFRAME"
            if body.get("save_consistency") and consistency.strip():
                setup = load_plan_setup(pdir)
                setup["pinned_notes"] = consistency.strip()
                save_plan_setup(pdir, setup)
            res = regenerate_frame(
                pdir,
                screen_key=f"asset_{slot['id']}" if slot else str(body.get("screen_key") or ""),
                shot_label=slot["label"] if slot else str(body.get("shot_label") or ""),
                start_s=body.get("start_s"),
                end_s=body.get("end_s"),
                note=str(body.get("note") or ""),
                board_consistency=consistency,
                model_id=body.get("model_id"),
                reference_screens=body.get("reference_screens") or [],
                dry_run=bool(body.get("dry_run")),
                subject=subject,
            )
            if res.get("ok"):
                res["thumb_url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{res['screen_key']}?thumb=1&t={int(time.time())}"
            return res

        try:
            return JSONResponse(await asyncio.to_thread(_run))
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404 if isinstance(e, LookupError) else 422)
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/generative-models")
    async def workflow_studio_plan_generative_models(workspace_id: int):
        """Generative-board node models: the image catalog plus Kie.ai / Pixazo video and LLM models, with cost data."""
        from distr.core.planning.gen_models import list_generative_models

        return JSONResponse({"models": await asyncio.to_thread(list_generative_models)})

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/generative-run")
    async def workflow_studio_plan_generative_run(workspace_id: int, payload: dict):
        """Run (or price with dry_run=true) one generative-board video or LLM node."""
        from distr.core.planning.gen_models import run_generative_node
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs

        def _run():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise ValueError("Workspace has no project folder configured.")
            body = payload or {}
            res = run_generative_node(
                _planning_dir(folder, root_path),
                screen_key=str(body.get("screen_key") or ""),
                model_id=str(body.get("model_id") or ""),
                prompt=str(body.get("prompt") or ""),
                reference_screens=body.get("reference_screens") or [],
                dry_run=bool(body.get("dry_run")),
            )
            # A finished LLM node output is also stored as one assistant turn in the plan chat, labelled board › node.
            if res.get("ok") and res.get("kind") == "llm" and str(res.get("text") or "").strip():
                from distr.core.planning.conversation import append_assistant_turn

                label = " › ".join(x for x in (str(body.get("board_title") or "").strip(), str(body.get("node_title") or "").strip()) if x) or "LLM node"
                chat_id = body.get("chat_id")
                try:
                    res["chat_id"] = append_assistant_turn(workspace_id, f"{label}\n\n{str(res['text']).strip()}",
                                                           chat_id=int(chat_id) if chat_id not in (None, "") else None)
                    res["chat_saved"] = True
                except Exception:
                    res["chat_saved"] = False
            return res

        try:
            return JSONResponse(await asyncio.to_thread(_run))
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404 if isinstance(e, LookupError) else 422)
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    def _final_render_board(workspace_id: int, board_id: int):
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.service import get_workspace

        workspace = get_workspace(workspace_id)
        board = next((item for item in (workspace or {}).get("items", []) if item["id"] == board_id), None)
        if not board or board["content_format"] != "wire":
            raise LookupError("Storyboard not found in this plan.")
        folder, root_path = _workspace_dirs(workspace_id)
        if not folder:
            raise ValueError("Workspace has no project folder configured.")
        return _planning_dir(folder, root_path), board

    def _resolve_board_audio_layers(workspace_id: int, board_content: str, planning_dir):
        import json
        import re
        from urllib.parse import unquote
        from distr.core.planning.assets import asset_path
        from distr.core.planning.gen_models import audio_path

        prefix = "# decisions-board-layers: "
        line = next((l for l in str(board_content or "").splitlines() if l.startswith(prefix)), None)
        if not line:
            return []
        try:
            raw_layers = json.loads(line[len(prefix):])
        except ValueError:
            return []
        if not isinstance(raw_layers, list):
            return []
        resolved = []
        for layer in raw_layers:
            if not isinstance(layer, dict) or layer.get("kind") != "audio":
                continue
            target = None
            screen_key = str(layer.get("screen_key") or "").strip()
            aid = str(layer.get("asset_id") or "").strip()
            url = str(layer.get("url") or "").strip()
            if not screen_key and url:
                m = re.search(r"/generative-audio/([^/?#]+)", url)
                if m:
                    screen_key = unquote(m.group(1))
            if not aid and url:
                m = re.search(r"/attachments/([^/?#]+)", url)
                if m:
                    aid = unquote(m.group(1))
            if screen_key:
                try:
                    candidate = audio_path(planning_dir, screen_key)
                    if candidate.is_file():
                        target = candidate
                except ValueError:
                    target = None
            elif aid:
                try:
                    candidate, _ = asset_path(workspace_id, aid)
                    if candidate and candidate.is_file():
                        target = candidate
                except Exception:
                    target = None
            if target:
                try:
                    start_s = max(0.0, float(layer.get("start") or 0.0))
                except (TypeError, ValueError):
                    start_s = 0.0
                try:
                    dur_val = float(layer.get("duration") or 0.0)
                    duration_s = dur_val if dur_val > 0 else None
                except (TypeError, ValueError):
                    duration_s = None
                resolved.append({"path": target, "start_s": start_s, "duration_s": duration_s})
        return resolved

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}")
    async def workflow_studio_plan_latest_final_render(workspace_id: int, board_id: int):
        from distr.core.planning.final_render import latest_final_render

        return await _plan_call(lambda: {"render": latest_final_render(_final_render_board(workspace_id, board_id)[0], board_id)})

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}")
    async def workflow_studio_plan_final_render(workspace_id: int, board_id: int, payload: FinalRenderRequest):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.final_render import render_final_video
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            planning_dir, board = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(planning_dir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            audio_layers = _resolve_board_audio_layers(workspace_id, board.get("content") or "", planning_dir)
            return render_final_video(
                planning_dir, board_id=board_id, run_id=payload.run_id, model_id=payload.model_id,
                prompt=payload.prompt, references=payload.reference_screens, duration=payload.duration_s,
                audio=audio, closing_frame=payload.closing_frame, closing_at=payload.closing_at_s,
                dry_run=payload.dry_run, audio_layers=audio_layers,
            )

        return await _plan_call(run)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/production-stages")
    async def workflow_studio_plan_production_stages(workspace_id: int):
        """Video production Kanban: the stored stage of each storyboard shot card in this plan."""
        from distr.core.kanban.production_stages import list_stages

        try:
            return JSONResponse({"stages": await asyncio.to_thread(list_stages, workspace_id)})
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/production-stages")
    async def workflow_studio_plan_production_stage_set(workspace_id: int, payload: dict):
        """Move one shot card to a production stage (concept, script, storyboard, generate, review, approved)."""
        from distr.core.kanban.production_stages import set_stage

        body = payload or {}
        try:
            return JSONResponse(await asyncio.to_thread(set_stage, workspace_id, body.get("board_id"), body.get("shot_key"), body.get("stage")))
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/generative-video/{screen_key}")
    async def workflow_studio_plan_generative_video(workspace_id: int, screen_key: str):
        """The .mp4 a generative-board video node produced."""
        from distr.core.planning.gen_models import video_path
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs

        def _find():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            target = video_path(_planning_dir(folder, root_path), screen_key)
            if not target.is_file():
                raise LookupError("No video for that node yet.")
            return target

        try:
            target = await asyncio.to_thread(_find)
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        return FileResponse(target, media_type="video/mp4", content_disposition_type="inline",
                            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/generative-audio/{screen_key}")
    async def workflow_studio_plan_generative_audio(workspace_id: int, screen_key: str):
        """The audio file a generative-board audio node produced."""
        import mimetypes
        from distr.core.planning.gen_models import audio_path
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs

        def _find():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            target = audio_path(_planning_dir(folder, root_path), screen_key)
            if not target.is_file():
                raise LookupError("No audio for that node yet.")
            return target

        try:
            target = await asyncio.to_thread(_find)
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        media_type = mimetypes.guess_type(target.name)[0] or "audio/wav"
        return FileResponse(target, media_type=media_type, content_disposition_type="inline",
                            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    def _film_bible_dir(workspace_id: int):
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs

        from distr.core.planning.stencil_ops import load_plan_setup

        folder, root_path = _workspace_dirs(workspace_id)
        if not folder:
            raise ValueError("Workspace has no project folder configured.")
        planning_dir = _planning_dir(folder, root_path)
        if load_plan_setup(planning_dir).get("plan_type") != "video":
            raise LookupError("The film bible is only available for video production plans.")
        return planning_dir

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/film-bible")
    async def workflow_studio_plan_film_bible_get(workspace_id: int):
        """Video plan film bible (.planning/film-bible.md). Unsaved bibles return the seeded headings; nothing is written."""
        from distr.core.planning.film_bible import read_film_bible

        try:
            return JSONResponse(await asyncio.to_thread(lambda: read_film_bible(_film_bible_dir(workspace_id))))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/film-bible")
    async def workflow_studio_plan_film_bible_put(workspace_id: int, payload: dict):
        """Save the film bible file and keep a dated history copy under .planning/history/film-bible/."""
        from distr.core.planning.film_bible import FilmBibleConflict, save_film_bible

        body = payload or {}
        try:
            result = await asyncio.to_thread(
                lambda: save_film_bible(_film_bible_dir(workspace_id), body.get("content"), body.get("expected_hash"))
            )
            return JSONResponse(result)
        except FilmBibleConflict as e:
            return JSONResponse({"detail": str(e)}, status_code=409)
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/film-bible/history")
    async def workflow_studio_plan_film_bible_history(workspace_id: int):
        """Saved versions of the film bible, newest first."""
        from distr.core.planning.film_bible import list_film_bible_history

        try:
            items = await asyncio.to_thread(lambda: list_film_bible_history(_film_bible_dir(workspace_id)))
            return JSONResponse({"items": items})
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/export-mp4")
    async def workflow_studio_plan_export_mp4(workspace_id: int, payload: dict):
        """Render the storyboard timeline to an H.264 MP4 using local FFmpeg."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.timeline_export import export_storyboard_mp4

        def _run():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise ValueError("Workspace has no project folder configured.")
            body = payload or {}
            res = export_storyboard_mp4(
                _planning_dir(folder, root_path),
                clips=list(body.get("clips") or []),
                board_name=str(body.get("board_name") or "storyboard"),
                audio_asset_id=body.get("audio_asset_id"),
            )
            res["download_url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/exports/{res['filename']}"
            return res

        try:
            return JSONResponse(await asyncio.to_thread(_run))
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/exports/{filename}")
    async def workflow_studio_plan_export_download(workspace_id: int, filename: str):
        """Download a previously exported storyboard MP4."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.timeline_export import resolve_export_file

        def _find():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            return resolve_export_file(_planning_dir(folder, root_path), filename)

        try:
            target = await asyncio.to_thread(_find)
        except (LookupError, ValueError) as e:
            return JSONResponse({"detail": str(e)}, status_code=404 if isinstance(e, LookupError) else 422)
        return FileResponse(
            target,
            media_type="video/mp4",
            filename=target.name,
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/media-files")
    async def workflow_studio_plan_media_files(workspace_id: int):
        """List audio/video media files inside the project's media/ folder for timeline auto-discovery."""
        from distr.core.planning.iface_shots import _workspace_dirs

        audio_exts = {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac"}

        def _scan():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                return []
            media_dir = Path(folder) / "media"
            if not media_dir.is_dir():
                return []
            items = []
            for p in sorted(media_dir.iterdir()):
                if not p.is_file():
                    continue
                ext = p.suffix.lower()
                if ext in audio_exts:
                    items.append({
                        "name": p.name,
                        "kind": "audio",
                        "url": f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/{p.name}",
                    })
            return items

        return JSONResponse({"items": await asyncio.to_thread(_scan)})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/media-files/{filename}")
    async def workflow_studio_plan_media_file_get(workspace_id: int, filename: str):
        """Stream an audio file from the project's media/ folder."""
        import mimetypes
        from distr.core.planning.iface_shots import _workspace_dirs

        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return JSONResponse({"detail": "Invalid filename."}, status_code=422)
        folder, _ = _workspace_dirs(workspace_id)
        if not folder:
            return JSONResponse({"detail": "Workspace has no project folder."}, status_code=404)
        media_root = (Path(folder) / "media").resolve()
        target = (media_root / filename).resolve()
        if media_root not in target.parents or not target.is_file():
            return JSONResponse({"detail": "Media file not found."}, status_code=404)
        mime, _ = mimetypes.guess_type(str(target))
        return FileResponse(target, media_type=mime or "application/octet-stream")

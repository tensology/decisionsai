"""Planning HTTP boundary. Existing URLs remain compatible."""
from pathlib import Path
from typing import Any

from fastapi import Body, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
import asyncio
import json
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


class BlenderPrevizRequest(BaseModel):
    engine: str = Field(default="eevee", max_length=24)
    hud: bool = True
    use_ai: bool = True
    scene_source: str = Field(default="auto", max_length=200)
    feedback: str = Field(default="", max_length=4000)
    parent_version: str | None = Field(default=None, max_length=16)
    duration_s: float = Field(gt=0, le=600, allow_inf_nan=False)
    shots: list[dict] = Field(min_length=1, max_length=64)
    spec_overrides: list[dict] | None = None
    board_context: str = Field(default="", max_length=12000)


class BlenderPrevizRerenderRequest(BaseModel):
    engine: str | None = Field(default=None, max_length=24)
    hud: bool | None = None


class BlenderPrevizExportKeyframesRequest(BaseModel):
    overwrite: bool = False


class FinalRenderPlanRequest(BaseModel):
    model_id: str
    duration_s: float = Field(gt=0, le=600, allow_inf_nan=False)
    shots: list[dict] = Field(min_length=1, max_length=64)
    closing_frame: str | None = None
    closing_at_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    chain_frames: bool = True
    burn_overlays: bool = False
    duck_audio: bool = True
    prompt_overrides: dict[str, str] | None = None


class FinalRenderReassembleRequest(BaseModel):
    closing_frame: str | None = None
    closing_at_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    burn_overlays: bool | None = None
    duck_audio: bool | None = None


class FinalRenderSegmentRegenRequest(BaseModel):
    prompt_override: str | None = Field(default=None, max_length=2000)


class VideoDirectorAuditRequest(BaseModel):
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

        def on_stage(stage: str, label: str):
            emit(("stage", {"stage": stage, "label": label}))

        def on_edit_preview(preview: dict):
            emit(("edit_preview", preview))

        def run():
            try:
                result = send_message(
                    workspace_id,
                    on_delta=on_delta,
                    on_stage=on_stage,
                    on_edit_preview=on_edit_preview,
                    **data.model_dump(),
                )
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
                    elif kind == "stage":
                        yield f"event: stage\ndata: {json_lib.dumps(item[1])}\n\n"
                    elif kind == "edit_preview":
                        yield f"event: edit_preview\ndata: {json_lib.dumps(item[1], default=str)}\n\n"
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
        return await _plan_call(save_interface_layout, workspace_id, nodes=data.nodes, notes=data.notes)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/capture-config")
    async def plan_capture_config_get(workspace_id: int):
        from distr.core.planning.iface_shots import workspace_capture_config
        return await _plan_call(workspace_capture_config, workspace_id)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/capture-config")
    async def plan_capture_config_save(workspace_id: int, payload: dict = Body(default_factory=dict)):
        from distr.core.planning.iface_shots import save_workspace_capture_config
        return await _plan_call(save_workspace_capture_config, workspace_id, payload=payload or {})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/live-preview")
    async def plan_live_preview_proxy(workspace_id: int, route: str = "/", lane: str = ""):
        from distr.core.planning.dom_inspector import fetch_live_preview_html
        try:
            html, status_code, origin = await asyncio.to_thread(
                fetch_live_preview_html, workspace_id, route, lane=lane,
            )
            return Response(
                html,
                status_code=status_code,
                media_type="text/html; charset=utf-8",
                headers={
                    "Cache-Control": "no-store",
                    "X-Live-Origin": origin,
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except PermissionError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except LookupError as exc:
            msg = str(exc)
            code = 404 if "workspace" in msg.lower() or "project not found" in msg.lower() else 503
            return JSONResponse({"detail": msg}, status_code=code)
        except Exception as exc:
            logger.info("Live preview proxy failed: %s", exc)
            return JSONResponse({"detail": "Local dev server did not respond."}, status_code=502)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/elements")
    async def plan_interface_shot_elements(workspace_id: int, screen_id: str):
        from distr.core.planning.dom_inspector import workspace_element_map
        return await _plan_call(workspace_element_map, workspace_id, screen_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/pins")
    async def plan_interface_shot_pins_get(workspace_id: int, screen_id: str):
        from distr.core.planning.dom_inspector import workspace_pins
        return await _plan_call(workspace_pins, workspace_id, screen_id)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/pins")
    async def plan_interface_shot_pins_save(workspace_id: int, screen_id: str, payload: dict = Body(default_factory=dict)):
        from distr.core.planning.dom_inspector import save_workspace_pins
        pins = payload.get("pins") if isinstance(payload, dict) else []
        return await _plan_call(save_workspace_pins, workspace_id, screen_id, pins=pins if isinstance(pins, list) else [])

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/stencil")
    async def plan_interface_shot_stencil(workspace_id: int, screen_id: str):
        from distr.core.planning.iface_shots import interface_shot_stencil
        return await _plan_call(interface_shot_stencil, workspace_id, screen_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/diff-recapture")
    async def plan_interface_shot_diff_recapture(workspace_id: int, screen_id: str, payload: dict = Body(default_factory=dict)):
        from distr.core.planning.iface_shots import diff_recapture_interface_shot
        body = payload if isinstance(payload, dict) else {}
        return await _plan_call(
            diff_recapture_interface_shot,
            workspace_id,
            screen_id=screen_id,
            route=str(body.get("route") or ""),
            lane=str(body.get("lane") or ""),
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/before")
    async def plan_interface_shot_before_file(workspace_id: int, screen_id: str, phone: bool = False):
        from distr.core.planning.iface_shots import interface_shot_before_file
        try:
            path, media = await asyncio.to_thread(interface_shot_before_file, workspace_id, screen_id, phone=phone)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        return FileResponse(path, media_type=media, content_disposition_type="inline",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @router.delete("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/before")
    async def plan_interface_shot_before_delete(workspace_id: int, screen_id: str):
        from distr.core.planning.iface_shots import clear_before_shot
        return await _plan_call(clear_before_shot, workspace_id, screen_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/export-scene")
    async def plan_interface_shot_export_scene(workspace_id: int, screen_id: str, payload: dict = Body(default_factory=dict)):
        from distr.core.planning.open_pencil_sync import workspace_export_scene
        body = payload if isinstance(payload, dict) else {}
        return await _plan_call(
            workspace_export_scene,
            workspace_id,
            screen_id,
            label=str(body.get("label") or ""),
            route=str(body.get("route") or ""),
            source_file=str(body.get("source_file") or ""),
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene")
    async def plan_interface_shot_scene_status(workspace_id: int, screen_id: str):
        from distr.core.planning.open_pencil_sync import workspace_scene_status
        return await _plan_call(workspace_scene_status, workspace_id, screen_id)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-diff")
    async def plan_interface_shot_scene_diff(workspace_id: int, screen_id: str, payload: dict = Body(default_factory=dict)):
        from distr.core.planning.open_pencil_sync import workspace_scene_diff
        body = payload if isinstance(payload, dict) else {}
        try:
            res = await asyncio.to_thread(
                workspace_scene_diff,
                workspace_id,
                screen_id,
                scene_path=str(body.get("scene_path") or ""),
            )
            return JSONResponse(res)
        except PermissionError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=403)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-document")
    async def plan_interface_shot_scene_document(workspace_id: int, screen_id: str):
        from distr.core.planning.open_pencil_sync import workspace_scene_document
        try:
            return JSONResponse(await asyncio.to_thread(workspace_scene_document, workspace_id, screen_id))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-save")
    async def plan_interface_shot_scene_save(workspace_id: int, screen_id: str, payload: dict = Body(default_factory=dict)):
        from distr.core.planning.open_pencil_sync import SceneRevisionConflict, workspace_scene_save
        body = payload if isinstance(payload, dict) else {}
        try:
            res = await asyncio.to_thread(
                workspace_scene_save,
                workspace_id,
                screen_id,
                body.get("scene"),
                expected_revision=body.get("expected_revision"),
            )
            return JSONResponse(res)
        except SceneRevisionConflict as exc:
            return JSONResponse(
                {"detail": str(exc), "current_revision": exc.current_revision},
                status_code=409,
            )
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-undo")
    async def plan_interface_shot_scene_undo(workspace_id: int, screen_id: str):
        from distr.core.planning.open_pencil_sync import workspace_scene_undo
        try:
            return JSONResponse(await asyncio.to_thread(workspace_scene_undo, workspace_id, screen_id))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-redo")
    async def plan_interface_shot_scene_redo(workspace_id: int, screen_id: str):
        from distr.core.planning.open_pencil_sync import workspace_scene_redo
        try:
            return JSONResponse(await asyncio.to_thread(workspace_scene_redo, workspace_id, screen_id))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-evidence/{kind}")
    async def scene_evidence(workspace_id: int, screen_id: str, kind: str, digest: str, state: str, viewport: int):
        from distr.core.planning.open_pencil_sync import workspace_scene_document
        if (kind not in {"original", "built"} or viewport not in {390, 1024, 1280, 1440}
                or state not in {"populated", "empty", "loading", "failure", "denied", "missing"}):
            return Response(status_code=404)
        try:
            saved = await asyncio.to_thread(workspace_scene_document, workspace_id, screen_id)
        except (LookupError, ValueError):
            return Response(status_code=404)
        if digest != saved["digest"]:
            return Response(status_code=409)
        folder = Path.home()/".decisions"/"evidence"/"scene-comparison"/str(workspace_id)/screen_id/digest
        path = folder/kind/f"{state}-{viewport}.png"
        if not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, no-store"})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}/scene-html")
    async def plan_interface_shot_scene_html(workspace_id: int, screen_id: str, state: str = "", viewport: int = 0):
        from distr.core.planning.open_pencil_sync import workspace_scene_html
        try:
            return JSONResponse(await asyncio.to_thread(workspace_scene_html, workspace_id, screen_id, state, viewport))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    def read_map(workspace_id, image=None):
        from distr.core.planning.service import PlanWorkspace, get_session, _has_site_map
        from distr.core.planning.sitemap_overview import overview, evidence_image
        with get_session() as db:
            workspace = db.get(PlanWorkspace, workspace_id)
            if not workspace or not _has_site_map(db, workspace.project_id):
                raise LookupError("Missing project")
            pid = workspace.project_id
        return evidence_image(pid, image) if image else overview(pid)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/site-map")
    async def plan_site_map(workspace_id: int):
        try:
            return JSONResponse(await asyncio.to_thread(read_map, workspace_id),
                                headers={"Cache-Control": "private, no-store"})
        except (OSError, LookupError, ValueError, TypeError):
            return JSONResponse({"detail": "Inventory unavailable"}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/site-map/images/{image}")
    async def plan_site_map_image(workspace_id: int, image: str):
        try:
            return Response(await asyncio.to_thread(read_map, workspace_id, image), media_type="image/png",
                            headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
        except (OSError, LookupError, ValueError, TypeError):
            return JSONResponse({"detail": "Evidence unavailable"}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/outline/{scene}")
    async def plan_outline(workspace_id: int, scene: str):
        from distr.core.planning.iface_shots import _load
        from distr.core.planning.open_pencil_sync import outline_image
        try:
            workspace, _ = await asyncio.to_thread(_load, workspace_id)
            path = await asyncio.to_thread(outline_image, workspace["project_id"], scene)
        except (OSError, ValueError, LookupError):
            return JSONResponse({"detail": "Outline unavailable"}, status_code=404)
        return FileResponse(path, media_type="image/svg+xml", headers={
            "Content-Security-Policy": "default-src 'none'; sandbox", "X-Content-Type-Options":"nosniff"})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/pencil-thumb/{screen_id}")
    async def plan_pencil_thumb(workspace_id: int, screen_id: str):
        from distr.core.planning.iface_shots import pencil_thumbnail_file
        try:
            path, media = await asyncio.to_thread(pencil_thumbnail_file, workspace_id, screen_id)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        except (OSError, LookupError):
            return JSONResponse({"detail": "Pencil thumbnail unavailable"}, status_code=404)
        return FileResponse(path, media_type=media, headers={
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "X-Content-Type-Options": "nosniff",
        })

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

                    require_design = bool(payload.get("require_design")) if isinstance(payload, dict) else False
                    created, skipped = [], []
                    designs = set()
                    previews = []
                    preview_only = payload.get("preview_only") is True
                    for page in pages:
                        if not isinstance(page, dict):
                            raise ValueError("Invalid page reference.")
                        change_state = str(page.get("changeState") or page.get("change_state") or "unchanged").lower()
                        if change_state not in {"new", "updating"}:
                            continue
                        route = str(page.get("route") or "").strip()
                        label = str(page.get("label") or route or "Page").strip()
                        ext_id = f"plan-page:{workspace_id}:{route or label}"
                        if require_design or page.get("screen_id") or page.get("scene_digest") or route.rstrip("/") in {"/shop/orders", "/shop/orders/:id/help"}:
                            from distr.core.planning.build_handoff import freeze_design_page, design_base
                            sid = str(page.get("screen_id") or "")
                            if not sid or not page.get("scene_digest"):
                                raise ValueError("Save a design before sending to Build.")
                            previous = (db.query(KanbanTicket)
                                .filter(KanbanTicket.source_provider == "plan_sitemap",
                                        KanbanTicket.source_external_id.startswith(ext_id + ":", autoescape=True),
                                        KanbanTicket.merged_into_ticket_id.is_(None))
                                .order_by(KanbanTicket.id.desc()).first())
                            digest = previous.source_external_id.rsplit(":", 1)[1] if previous else None
                            retry = digest == page["scene_digest"]
                            base = None if retry else design_base(workspace_id, sid, digest)
                            page = freeze_design_page(workspace_id, page, base=base)
                            previews.append(previous.description if retry else page["description"])
                            if preview_only:
                                continue
                            ext_id += ":" + page["scene_digest"]
                            designs.add(route)
                        if preview_only:
                            raise ValueError("Select a saved design for preview.")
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
                        from distr.core.planning.build_handoff import build_ticket_context_notes
                        ticket = KanbanTicket(
                            lane_id=backlog.id,
                            linked_project_id=ws.project_id or board.default_project_id,
                            title=f"{prefix}: {label}"[:200],
                            description=(custom_desc or default_desc)[:12000],
                            context_notes=build_ticket_context_notes(workspace_id, page),
                            source_provider="plan_sitemap",
                            source_external_id=ext_id,
                        )
                        db.add(ticket)
                        db.flush()
                        created.append({"id": ticket.id, "title": ticket.title, "route": route, "change_state": change_state})
                    if preview_only:
                        return {"previews": previews}
                    db.commit()
                    lane_id = backlog.id
                from distr.core.kanban.ticket_work_thread import ensure_ticket_work_thread
                for record in created + skipped:
                    if record["route"] in designs:
                        record["thread_id"] = ensure_ticket_work_thread(record["id"])
                        if not record["thread_id"]:
                            raise ValueError("Ticket saved but Development thread unavailable. Retry Send to Build.")
                        from distr.core.planning.build_handoff import link_design_thread
                        link_design_thread(record["id"], record["thread_id"])
                return {"success": True, "created": created, "skipped": skipped, "backlog_lane_id": lane_id}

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
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.timeline_export import _safe_media_path

        folder, _ = _workspace_dirs(workspace_id)
        proj_folder = Path(folder) if folder else None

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
            if not isinstance(layer, dict) or layer.get("kind") != "audio" or layer.get("muted"):
                continue
            target = None
            screen_key = str(layer.get("screen_key") or "").strip()
            aid = str(layer.get("asset_id") or "").strip()
            mpath = str(layer.get("media_path") or "").strip()
            url = str(layer.get("url") or "").strip()
            if not screen_key and url:
                m = re.search(r"/generative-audio/([^/?#]+)", url)
                if m:
                    screen_key = unquote(m.group(1))
            if not aid and url:
                m = re.search(r"/attachments/([^/?#]+)", url)
                if m:
                    aid = unquote(m.group(1))
            if mpath and proj_folder:
                target = _safe_media_path(proj_folder, mpath)
            elif screen_key:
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
                stem = str(layer.get("stem") or layer.get("lane") or "").strip().lower()
                resolved.append({
                    "path": target,
                    "start_s": start_s,
                    "duration_s": duration_s,
                    "source_start": max(0.0, float(layer.get("source_start") or 0.0)),
                    "volume": max(0.0, min(2.0, float(layer.get("volume", 1.0)))),
                    "is_music": stem == "music" or "music" in stem,
                })
        return resolved

    def _resolve_board_text_layers(board_content: str):
        import json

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
        return [
            l for l in raw_layers
            if isinstance(l, dict)
            and l.get("kind") in {"text", "card"}
            and not l.get("hidden")
            and str(l.get("text") or l.get("title") or "").strip()
        ]

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}")
    async def workflow_studio_plan_latest_final_render(workspace_id: int, board_id: int):
        from distr.core.planning.final_render import latest_final_render, list_final_renders
        from distr.core.planning.video_director import director_status

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            return {
                "render": latest_final_render(pdir, board_id),
                "versions": list_final_renders(pdir, board_id),
                "director": director_status(),
            }

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/plan")
    async def workflow_studio_plan_final_render_plan(workspace_id: int, board_id: int, payload: FinalRenderPlanRequest):
        from distr.core.planning.blender_previz import latest_previz
        from distr.core.planning.film_bible import read_film_bible
        from distr.core.planning.final_render import plan_render_segments
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            pdir, board = _final_render_board(workspace_id, board_id)
            setup = load_plan_setup(pdir)
            bible = (read_film_bible(pdir) or {}).get("content") or ""
            previz = latest_previz(pdir, board_id)
            text_layers = _resolve_board_text_layers(board.get("content") or "")
            return plan_render_segments(
                pdir,
                board_id=board_id,
                model_id=payload.model_id,
                shots=payload.shots,
                duration_s=payload.duration_s,
                closing_frame=payload.closing_frame,
                closing_at_s=payload.closing_at_s,
                chain_frames=payload.chain_frames,
                burn_overlays=payload.burn_overlays,
                duck_audio=payload.duck_audio,
                film_bible_text=bible,
                setup_notes=str(setup.get("notes") or ""),
                previz_spec=(previz or {}).get("spec"),
                text_layers=text_layers,
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs")
    async def workflow_studio_plan_final_render_start(workspace_id: int, board_id: int, payload: FinalRenderPlanRequest):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.blender_previz import latest_previz
        from distr.core.planning.film_bible import read_film_bible
        from distr.core.planning.final_render import plan_render_segments, start_final_render_job
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            pdir, board = _final_render_board(workspace_id, board_id)
            setup = load_plan_setup(pdir)
            bible = (read_film_bible(pdir) or {}).get("content") or ""
            previz = latest_previz(pdir, board_id)
            content = board.get("content") or ""
            audio_layers = _resolve_board_audio_layers(workspace_id, content, pdir)
            text_layers = _resolve_board_text_layers(content)
            plan = plan_render_segments(
                pdir,
                board_id=board_id,
                model_id=payload.model_id,
                shots=payload.shots,
                duration_s=payload.duration_s,
                closing_frame=payload.closing_frame,
                closing_at_s=payload.closing_at_s,
                chain_frames=payload.chain_frames,
                burn_overlays=payload.burn_overlays,
                duck_audio=payload.duck_audio,
                film_bible_text=bible,
                setup_notes=str(setup.get("notes") or ""),
                previz_spec=(previz or {}).get("spec"),
                text_layers=text_layers,
            )
            attachment = (setup["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            overrides = {int(k): v for k, v in (payload.prompt_overrides or {}).items() if str(k).isdigit()}
            return start_final_render_job(
                pdir,
                board_id=board_id,
                plan=plan,
                audio=audio,
                audio_layers=audio_layers,
                text_layers=text_layers,
                prompt_overrides=overrides,
                background=True,
            )

        return await _plan_call(run)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}")
    async def workflow_studio_plan_final_render_job_status(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.final_render import _validate_version, _version_dir, _read_job

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            job = _read_job(_version_dir(pdir, board_id, _validate_version(version)))
            if not job:
                raise LookupError(f"Final render {version} was not found.")
            return job

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/resume")
    async def workflow_studio_plan_final_render_job_resume(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.final_render import resume_final_render_job
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            pdir, board = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(pdir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            content = board.get("content") or ""
            return resume_final_render_job(
                pdir,
                board_id=board_id,
                version=version,
                audio=audio,
                audio_layers=_resolve_board_audio_layers(workspace_id, content, pdir),
                text_layers=_resolve_board_text_layers(content),
                background=True,
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/cancel")
    async def workflow_studio_plan_final_render_job_cancel(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.final_render import cancel_final_render_job

        return await _plan_call(lambda: cancel_final_render_job(_final_render_board(workspace_id, board_id)[0], board_id=board_id, version=version))

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/broadcast")
    async def workflow_studio_plan_final_render_broadcast(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.cutroom_broadcast import export_multi_aspect
        from distr.core.planning.final_render import _validate_version, _version_dir

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            ver = _validate_version(version)
            vdir = _version_dir(pdir, board_id, ver)
            master = vdir / "final.mp4"
            if not master.is_file():
                raise LookupError(f"Final render MP4 for {ver} was not found.")
            res = export_multi_aspect(
                master,
                vdir / "broadcast",
                aspects=("16:9", "9:16", "1:1"),
                normalize_audio=True,
            )
            return {"version": ver, **res}

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/reassemble")
    async def workflow_studio_plan_final_render_reassemble(
        workspace_id: int, board_id: int, version: str, payload: FinalRenderReassembleRequest
    ):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.final_render import reassemble_final_render
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            pdir, board = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(pdir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            content = board.get("content") or ""
            return reassemble_final_render(
                pdir,
                board_id=board_id,
                version=version,
                audio=audio,
                audio_layers=_resolve_board_audio_layers(workspace_id, content, pdir),
                text_layers=_resolve_board_text_layers(content),
                closing_frame=payload.closing_frame,
                closing_at_s=payload.closing_at_s,
                burn_overlays=payload.burn_overlays,
                duck_audio=payload.duck_audio,
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/segments/{segment_index}/regenerate")
    async def workflow_studio_plan_final_render_regen_segment(
        workspace_id: int, board_id: int, version: str, segment_index: int, payload: FinalRenderSegmentRegenRequest
    ):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.final_render import regenerate_final_segment
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            pdir, board = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(pdir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            content = board.get("content") or ""
            return regenerate_final_segment(
                pdir,
                board_id=board_id,
                version=version,
                segment_index=segment_index,
                prompt_override=payload.prompt_override,
                audio=audio,
                audio_layers=_resolve_board_audio_layers(workspace_id, content, pdir),
                text_layers=_resolve_board_text_layers(content),
                background=True,
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/audit")
    async def workflow_studio_plan_final_render_audit(
        workspace_id: int, board_id: int, version: str, payload: VideoDirectorAuditRequest
    ):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.blender_previz import _version_dir as previz_vdir, latest_previz
        from distr.core.planning.stencil_ops import load_plan_setup
        from distr.core.planning.video_director import audit_final_render

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(pdir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            previz = latest_previz(pdir, board_id)
            previz_mp4 = (previz_vdir(pdir, board_id, previz["version"]) / "previz.mp4") if previz and previz.get("version") else None
            return audit_final_render(pdir, board_id=board_id, version=version, audio_path=audio, previz_mp4=previz_mp4, dry_run=payload.dry_run)

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/patch-range")
    async def workflow_studio_plan_final_render_patch_range(
        workspace_id: int, board_id: int, version: str, payload: dict[str, Any] = Body(default_factory=dict)
    ):
        from distr.core.planning.cutroom_patch import patch_final_range

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            return patch_final_range(
                pdir,
                board_id=board_id,
                base_version=version,
                start_s=float(payload.get("start_s") or 0.0),
                end_s=float(payload.get("end_s") or 3.0),
                model_id=str(payload.get("model_id") or "kie:kling-4.0/flash-reference-to-video:720p"),
                prompt=str(payload.get("prompt") or "").strip(),
                ref_keys=list(payload.get("ref_keys") or []),
                use_previz_guide=bool(payload.get("use_previz_guide", True)),
                dry_run=bool(payload.get("dry_run", False)),
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/extend-tail")
    async def workflow_studio_plan_final_render_extend_tail(
        workspace_id: int, board_id: int, version: str, payload: dict[str, Any] = Body(default_factory=dict)
    ):
        from distr.core.planning.cutroom_patch import extend_final_tail

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            return extend_final_tail(
                pdir,
                board_id=board_id,
                base_version=version,
                extend_s=float(payload.get("extend_s") or 2.0),
                model_id=str(payload.get("model_id") or "kie:kling-2.6/image-to-video"),
                prompt=str(payload.get("prompt") or "Subtle living idle hold: gentle breathing, tiny ear flicks, soft ambient light reflection, locked camera framing.").strip(),
                dry_run=bool(payload.get("dry_run", False)),
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/promote")
    async def workflow_studio_plan_final_render_promote(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.cutroom_promote import promote_final_to_storyboard

        def run():
            _final_render_board(workspace_id, board_id)
            return promote_final_to_storyboard(workspace_id, board_id, version)

        return await _plan_call(run)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/qa-pins")
    async def workflow_studio_plan_final_render_qa_pins(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.cutroom_cinetic import extract_qa_pins

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            pins_file = pdir / "final-renders" / f"board-{int(board_id)}" / version / "qa_pins.json"
            if pins_file.is_file():
                try:
                    return {"version": version, "pins": json.loads(pins_file.read_text(encoding="utf-8"))}
                except Exception:
                    pass
            return {"version": version, "pins": extract_qa_pins(pdir, board_id, version)}

        return await _plan_call(run)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/final-render/{board_id}/jobs/{version}/media")
    async def workflow_studio_plan_final_render_job_media(workspace_id: int, board_id: int, version: str, segment: int | None = None):
        from distr.core.planning.final_render import get_final_render_media

        def _find():
            pdir, _ = _final_render_board(workspace_id, board_id)
            return get_final_render_media(pdir, board_id, version, segment=segment)

        try:
            target, media_type = await asyncio.to_thread(_find)
        except (LookupError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404 if isinstance(exc, LookupError) else 422)
        return FileResponse(target, media_type=media_type, content_disposition_type="inline",
                            headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"})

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

    def _discover_blend_sources(workspace_id: int, planning_dir: Path) -> list[dict]:
        from distr.core.planning.assets import asset_path
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.stencil_ops import load_plan_setup

        sources: list[dict] = []
        seen_paths: set[Path] = set()

        env_entry = (load_plan_setup(planning_dir).get("assets") or {}).get("environment") or {}
        asset_id = env_entry.get("asset_id")
        if asset_id:
            try:
                path, meta = asset_path(workspace_id, asset_id)
                resolved = Path(path).resolve()
                if resolved.is_file() and resolved.suffix.lower() == ".blend":
                    seen_paths.add(resolved)
                    sources.append({
                        "id": "attached",
                        "name": str(meta.get("name") or env_entry.get("name") or resolved.name),
                        "path": resolved,
                        "source": "attached",
                    })
            except Exception:
                pass

        try:
            folder, _ = _workspace_dirs(workspace_id)
        except Exception:
            folder = None
        if folder:
            root_dir = Path(folder).resolve()
            candidates: list[Path] = []
            for search_dir in (root_dir / "media", root_dir):
                if search_dir.is_dir():
                    candidates.extend(sorted(search_dir.glob("*.blend")))
            for cand in candidates:
                if cand.name.startswith(".") or not cand.is_file():
                    continue
                resolved = cand.resolve()
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                try:
                    rel_posix = resolved.relative_to(root_dir).as_posix()
                except ValueError:
                    rel_posix = resolved.name
                if ".planning/" in rel_posix or rel_posix.startswith(".planning"):
                    continue
                sources.append({
                    "id": f"project:{rel_posix}",
                    "name": resolved.name,
                    "rel_path": rel_posix,
                    "path": resolved,
                    "source": "project",
                })
        return sources

    def _resolve_blend_asset(workspace_id: int, planning_dir, scene_source: str = "auto") -> tuple[Path | None, str | None, list[dict]]:
        sources = _discover_blend_sources(workspace_id, Path(planning_dir))
        public = [{"id": s["id"], "name": s["name"], "source": s["source"]} for s in sources]
        mode_sel = str(scene_source or "auto").strip()
        if mode_sel == "ai_3d":
            return None, None, public
        if mode_sel == "auto":
            if sources:
                return sources[0]["path"], sources[0]["name"], public
            return None, None, public
        for item in sources:
            if item["id"] == mode_sel:
                return item["path"], item["name"], public
        if sources:
            return sources[0]["path"], sources[0]["name"], public
        return None, None, public

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}")
    async def workflow_studio_plan_blender_previz_state(workspace_id: int, board_id: int, scene_source: str = "auto"):
        from distr.core.planning.blender_previz import (
            blender_status,
            inspect_blend_scene,
            latest_previz,
            list_previz_versions,
        )

        def run():
            planning_dir, _ = _final_render_board(workspace_id, board_id)
            blend_path, blend_name, available_blends = _resolve_blend_asset(workspace_id, planning_dir, scene_source=scene_source)
            try:
                scene_info = inspect_blend_scene(planning_dir, board_id, blend_path)
            except Exception:
                scene_info = {
                    "mode": "blend" if blend_path else "generated_3d",
                    "blend_name": blend_name,
                    "object_count": 0,
                    "objects": [],
                    "cameras": [],
                }
            if blend_name and not scene_info.get("blend_name"):
                scene_info["blend_name"] = blend_name
            return {
                "blender": blender_status(),
                "scene_source": scene_info,
                "available_blends": available_blends,
                "latest": latest_previz(planning_dir, board_id),
                "versions": list_previz_versions(planning_dir, board_id),
            }

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}")
    async def workflow_studio_plan_blender_previz_render(workspace_id: int, board_id: int, payload: BlenderPrevizRequest):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.blender_previz import render_blender_previz
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            planning_dir, board = _final_render_board(workspace_id, board_id)
            blend_path, _, _ = _resolve_blend_asset(workspace_id, planning_dir, scene_source=payload.scene_source)
            attachment = (load_plan_setup(planning_dir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            audio_layers = _resolve_board_audio_layers(workspace_id, board.get("content") or "", planning_dir)
            return render_blender_previz(
                planning_dir,
                board_id=board_id,
                shots=payload.shots,
                duration_s=payload.duration_s,
                blend_path=blend_path,
                audio=audio,
                audio_layers=audio_layers,
                engine=payload.engine,
                hud=payload.hud,
                feedback=payload.feedback,
                parent_version=payload.parent_version,
                spec_overrides=payload.spec_overrides,
                use_ai=payload.use_ai,
                board_context=payload.board_context,
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}/{version}/rerender")
    async def workflow_studio_plan_blender_previz_rerender(
        workspace_id: int, board_id: int, version: str, payload: BlenderPrevizRerenderRequest
    ):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.blender_previz import rerender_from_blend
        from distr.core.planning.stencil_ops import load_plan_setup

        def run():
            planning_dir, board = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(planning_dir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            audio_layers = _resolve_board_audio_layers(workspace_id, board.get("content") or "", planning_dir)
            return rerender_from_blend(
                planning_dir,
                board_id=board_id,
                version=version,
                audio=audio,
                audio_layers=audio_layers,
                engine=payload.engine,
                hud=payload.hud,
            )

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}/{version}/open-blender")
    async def workflow_studio_plan_blender_previz_open(workspace_id: int, board_id: int, version: str):
        from distr.core.planning.blender_previz import open_in_blender

        def run():
            planning_dir, _ = _final_render_board(workspace_id, board_id)
            return open_in_blender(planning_dir, board_id=board_id, version=version)

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}/{version}/export-keyframes")
    async def workflow_studio_plan_blender_previz_keyframes(
        workspace_id: int, board_id: int, version: str, payload: BlenderPrevizExportKeyframesRequest
    ):
        from distr.core.planning.blender_previz import export_previz_keyframes

        def run():
            planning_dir, _ = _final_render_board(workspace_id, board_id)
            return export_previz_keyframes(planning_dir, board_id=board_id, version=version, overwrite=payload.overwrite)

        return await _plan_call(run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}/{version}/audit")
    async def workflow_studio_plan_blender_previz_audit(
        workspace_id: int, board_id: int, version: str, payload: VideoDirectorAuditRequest
    ):
        from distr.core.planning.assets import asset_path
        from distr.core.planning.stencil_ops import load_plan_setup
        from distr.core.planning.video_director import audit_blender_preview

        def run():
            pdir, _ = _final_render_board(workspace_id, board_id)
            attachment = (load_plan_setup(pdir)["assets"].get("audio") or {}).get("asset_id")
            audio, _ = asset_path(workspace_id, attachment) if attachment else (None, None)
            return audit_blender_preview(pdir, board_id=board_id, version=version, audio_path=audio, dry_run=payload.dry_run)

        return await _plan_call(run)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/blender-previz/{board_id}/{version}/media/{kind}")
    async def workflow_studio_plan_blender_previz_media(workspace_id: int, board_id: int, version: str, kind: str):
        from distr.core.planning.blender_previz import get_previz_media

        def _find():
            planning_dir, _ = _final_render_board(workspace_id, board_id)
            return get_previz_media(planning_dir, board_id, version, kind)

        try:
            target, media_type = await asyncio.to_thread(_find)
        except (LookupError, ValueError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404 if isinstance(exc, LookupError) else 422)
        disposition = "attachment" if kind == "blend" else "inline"
        return FileResponse(
            target,
            media_type=media_type,
            filename=target.name if kind == "blend" else None,
            content_disposition_type=disposition,
            headers={"Cache-Control": "private, max-age=60", "X-Content-Type-Options": "nosniff"},
        )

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

    def _clamp_export_dim(raw, default: int) -> int:
        try:
            val = int(raw) if raw is not None else int(default)
        except (TypeError, ValueError):
            val = int(default)
        val = max(320, min(3840, val))
        return val if val % 2 == 0 else val - 1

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
                project_folder=Path(folder),
                audio_layers=list(body.get("audio_layers") or []),
                visual_layers=list(body.get("visual_layers") or []),
                width=_clamp_export_dim(body.get("width"), 1280),
                height=_clamp_export_dim(body.get("height"), 720),
            )
            res["download_url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/exports/{res['filename']}"
            return res

        try:
            return JSONResponse(await asyncio.to_thread(_run))
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/export-mp4/jobs")
    async def workflow_studio_plan_export_mp4_job_start(workspace_id: int, payload: dict):
        """Start an asynchronous FFmpeg + Playwright Cutroom MP4 export job."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.timeline_export import start_export_job

        def _start():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise ValueError("Workspace has no project folder configured.")
            body = payload or {}
            return start_export_job(
                _planning_dir(folder, root_path),
                clips=list(body.get("clips") or []),
                board_name=str(body.get("board_name") or "storyboard"),
                audio_asset_id=body.get("audio_asset_id"),
                project_folder=Path(folder),
                audio_layers=list(body.get("audio_layers") or []),
                visual_layers=list(body.get("visual_layers") or []),
                workspace_id=workspace_id,
                width=_clamp_export_dim(body.get("width"), 1280),
                height=_clamp_export_dim(body.get("height"), 720),
                fps=int(body.get("fps") or 24),
                burn_captions=bool(body.get("burn_captions", False)),
                normalize_lufs=bool(body.get("normalize_lufs", False)),
            )

        try:
            job = await asyncio.to_thread(_start)
            return JSONResponse(job, status_code=202)
        except ValueError as e:
            return JSONResponse({"detail": str(e)}, status_code=422)
        except Exception as e:
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/export-mp4/jobs/{job_id}")
    async def workflow_studio_plan_export_mp4_job_status(workspace_id: int, job_id: str):
        """Poll asynchronous MP4 export job progress."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.timeline_export import get_export_job

        def _get():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            return get_export_job(_planning_dir(folder, root_path), job_id)

        try:
            return JSONResponse(await asyncio.to_thread(_get))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/export-mp4/jobs/{job_id}/cancel")
    async def workflow_studio_plan_export_mp4_job_cancel(workspace_id: int, job_id: str):
        """Cancel an in-flight asynchronous MP4 export job."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.timeline_export import cancel_export_job

        def _cancel():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            return cancel_export_job(_planning_dir(folder, root_path), job_id)

        try:
            return JSONResponse(await asyncio.to_thread(_cancel))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/media-waveform")
    async def workflow_studio_plan_media_waveform(workspace_id: int, path: str, peaks: int = 160):
        """Return normalized 0..1 audio waveform peaks (cached in .planning/waveforms/)."""
        import hashlib
        import shutil
        import struct
        import subprocess
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.timeline_export import _safe_media_path

        n_peaks = max(24, min(400, int(peaks or 160)))

        def _compute():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            media_file = _safe_media_path(Path(folder), path)
            if media_file is None:
                raise LookupError("Media file not found.")
            pdir = _planning_dir(folder, root_path)
            wdir = pdir / "waveforms"
            wdir.mkdir(parents=True, exist_ok=True)
            st = media_file.stat()
            cache_key = hashlib.sha1(f"{media_file}:{st.st_mtime_ns}:{st.st_size}:{n_peaks}".encode("utf-8")).hexdigest()[:20]
            cache_file = wdir / f"{cache_key}.json"
            if cache_file.is_file():
                try:
                    return json.loads(cache_file.read_text(encoding="utf-8"))
                except Exception:
                    pass
            ffmpeg = shutil.which("ffmpeg")
            if not ffmpeg:
                return {"peaks": [0.35] * n_peaks, "duration_s": 0.0}
            proc = subprocess.Popen(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(media_file), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            import array as _array
            import sys as _sys
            chunk_peaks: list[tuple[int, int]] = []
            total_samples = 0
            try:
                assert proc.stdout is not None
                # Stream 128 KiB (65,536 s16le samples = ~8.19s) per chunk to avoid RAM spikes on long videos.
                sub_bucket_samples = 256  # 32 ms resolution
                leftover = b""
                while True:
                    chunk = proc.stdout.read(131072)
                    if not chunk:
                        break
                    buf = leftover + chunk
                    usable = len(buf) - (len(buf) % 2)
                    leftover = buf[usable:]
                    if usable <= 0:
                        continue
                    arr = _array.array("h")
                    arr.frombytes(buf[:usable])
                    if _sys.byteorder != "little":
                        arr.byteswap()
                    n_arr = len(arr)
                    for off in range(0, n_arr, sub_bucket_samples):
                        seg = arr[off : off + sub_bucket_samples]
                        pk = max(abs(min(seg)), abs(max(seg))) if seg else 0
                        chunk_peaks.append((total_samples + off, pk))
                    total_samples += n_arr
                proc.wait(timeout=45)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
            if total_samples == 0 or not chunk_peaks:
                res = {"peaks": [0.05] * n_peaks, "duration_s": 0.0}
                cache_file.write_text(json.dumps(res), encoding="utf-8")
                return res
            duration_s = round(total_samples / 8000.0, 2)
            raw_peaks = [0] * n_peaks
            for sample_idx, pk in chunk_peaks:
                b_idx = min(n_peaks - 1, int(sample_idx * n_peaks / max(1, total_samples)))
                if pk > raw_peaks[b_idx]:
                    raw_peaks[b_idx] = pk
            # Floor normalization at -24 dBFS (2048/32768) so near-silent room tone doesn't render as 1.0 full scale.
            max_seen = max(2048, max(raw_peaks) if raw_peaks else 1)
            out_peaks = [round(min(1.0, pk / max_seen), 3) for pk in raw_peaks]
            res = {"peaks": out_peaks, "duration_s": duration_s}
            cache_file.write_text(json.dumps(res), encoding="utf-8")
            return res

        try:
            return JSONResponse(await asyncio.to_thread(_compute))
        except LookupError as e:
            return JSONResponse({"detail": str(e)}, status_code=404)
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
            media_type="text/vtt" if filename.endswith(".vtt") else "video/mp4",
            filename=target.name,
            headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/media-files")
    async def workflow_studio_plan_media_files(workspace_id: int):
        """Recursively list media assets and HyperFrames compositions under the project's media/ folder."""
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.tutorial_import import list_hyperframe_compositions

        ext_kind = {
            ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".ogg": "audio", ".flac": "audio", ".aac": "audio",
            ".mp4": "video", ".mov": "video", ".m4v": "video", ".webm": "video",
            ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image",
            ".svg": "svg",
            ".vtt": "captions", ".srt": "captions",
            ".pdf": "document", ".md": "document", ".html": "document", ".woff2": "document",
        }

        def _scan():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                return {"items": [], "hyperframes": []}
            media_dir = (Path(folder) / "media").resolve()
            if not media_dir.is_dir():
                return {"items": [], "hyperframes": []}
            items = []
            for p in sorted(media_dir.rglob("*")):
                if not p.is_file() or any(part.startswith(".") for part in p.relative_to(media_dir).parts):
                    continue
                rel = p.relative_to(media_dir).as_posix()
                if rel.startswith("hyperframes/"):
                    continue
                kind = ext_kind.get(p.suffix.lower())
                if not kind:
                    continue
                items.append({
                    "name": p.name,
                    "rel_path": rel,
                    "kind": kind,
                    "size": int(p.stat().st_size),
                    "url": f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/{rel}",
                })
            hfs = [
                {
                    **hf,
                    "entry_url": f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/hyperframes/{hf['slug']}/index.html",
                }
                for hf in list_hyperframe_compositions(media_dir)
            ]
            return {"items": items, "hyperframes": hfs}

        return JSONResponse(await asyncio.to_thread(_scan))

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/media-files/upload")
    async def workflow_studio_plan_media_file_upload(
        workspace_id: int, file: UploadFile = File(...), category: str = "images"
    ):
        """Upload an image, SVG, video, audio, or VTT file into the project's media/ folder."""
        import re as _re
        from distr.core.planning.iface_shots import _workspace_dirs

        allowed_cats = {"images", "videos", "audio", "captions", "assets"}
        allowed_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".ogg", ".vtt", ".pdf"}
        ext_kind = {
            ".mp3": "audio", ".wav": "audio", ".m4a": "audio", ".ogg": "audio",
            ".mp4": "video", ".mov": "video", ".webm": "video",
            ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image", ".gif": "image",
            ".svg": "svg", ".vtt": "captions", ".pdf": "document",
        }
        cat = str(category or "images").strip().lower()
        if cat not in allowed_cats:
            cat = "assets"
        folder, _ = _workspace_dirs(workspace_id)
        if not folder:
            return JSONResponse({"detail": "Workspace has no project folder."}, status_code=404)
        raw_name = Path(file.filename or "upload.bin").name
        ext = Path(raw_name).suffix.lower()
        if ext not in allowed_exts:
            return JSONResponse({"detail": f"Unsupported media file type: {ext}"}, status_code=422)
        safe_stem = _re.sub(r"[^A-Za-z0-9._-]+", "-", Path(raw_name).stem).strip("-.") or "media"
        dest_dir = (Path(folder) / "media" / cat).resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = (dest_dir / f"{safe_stem}{ext}").resolve()
        if dest.exists():
            import time as _t
            dest = (dest_dir / f"{safe_stem}-{int(_t.time())}{ext}").resolve()
        max_upload_bytes = 250 * 1024 * 1024
        part_dest = dest.with_name(f".{dest.name}.part")
        total_written = 0
        try:
            with part_dest.open("wb") as out_fh:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total_written += len(chunk)
                    if total_written > max_upload_bytes:
                        out_fh.close()
                        part_dest.unlink(missing_ok=True)
                        return JSONResponse({"detail": "File exceeds 250 MB upload limit."}, status_code=422)
                    await asyncio.to_thread(out_fh.write, chunk)
            await asyncio.to_thread(part_dest.replace, dest)
        except Exception:
            part_dest.unlink(missing_ok=True)
            raise
        rel = f"{cat}/{dest.name}"
        return JSONResponse({
            "name": dest.name,
            "rel_path": rel,
            "kind": ext_kind.get(ext, "document"),
            "size": total_written,
            "url": f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/{rel}",
        })

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/hyperframes")
    async def workflow_studio_plan_hyperframe_create(workspace_id: int, payload: dict):
        """Scaffold a new seekable HyperFrames composition under media/hyperframes/<slug>/."""
        import re as _re
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.tutorial_import import scaffold_hyperframe_composition

        folder, _ = _workspace_dirs(workspace_id)
        if not folder:
            return JSONResponse({"detail": "Workspace has no project folder."}, status_code=404)
        body = payload or {}
        title = str(body.get("title") or body.get("name") or "Chapter card").strip()[:90]
        subtitle = str(body.get("subtitle") or "").strip()[:140]
        accent = str(body.get("accent_color") or "#f97316").strip()
        try:
            duration_s = max(0.5, min(60.0, float(body.get("duration_s") or 4.0)))
        except (TypeError, ValueError):
            duration_s = 4.0
        slug = _re.sub(r"[^a-z0-9-]+", "-", (body.get("slug") or body.get("name") or title).lower()).strip("-")[:48] or "card"
        hf_dir = (Path(folder) / "media" / "hyperframes" / slug).resolve()
        if hf_dir.exists():
            import time as _t
            slug = f"{slug}-{int(_t.time()) % 10000}"
            hf_dir = (Path(folder) / "media" / "hyperframes" / slug).resolve()
        created = await asyncio.to_thread(
            _scaffold_hf, folder, body, slug, title, subtitle, accent, duration_s
        )
        created["entry_url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/hyperframes/{created['slug']}/index.html"
        return JSONResponse(created)

    def _scaffold_hf(folder: str, body: dict, slug: str, title: str, subtitle: str, accent: str, duration_s: float) -> dict:
        from distr.core.planning.cutroom_3d_templates import THREE_D_TEMPLATES, scaffold_3d_hyperframe
        from distr.core.planning.tutorial_import import scaffold_hyperframe_composition

        hf_dir = (Path(folder) / "media" / "hyperframes" / slug).resolve()
        tpl = str(body.get("template") or "").strip()
        if tpl in THREE_D_TEMPLATES:
            return scaffold_3d_hyperframe(
                hf_dir,
                template=tpl,
                title=title,
                subtitle=subtitle,
                badge=str(body.get("badge") or ""),
                media_rel_path=str(body.get("media_path") or ""),
                accent_color=accent,
                duration_s=duration_s,
                tilt_x=float(body.get("tilt_x") if body.get("tilt_x") is not None else 12.0),
                tilt_y=float(body.get("tilt_y") if body.get("tilt_y") is not None else -14.0),
                orbit_deg=float(body.get("orbit_deg") if body.get("orbit_deg") is not None else 16.0),
            )
        return scaffold_hyperframe_composition(
            hf_dir, title=title, subtitle=subtitle, accent_color=accent, duration_s=duration_s
        )

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/production-mode")
    async def workflow_studio_plan_production_mode_set(workspace_id: int, payload: dict):
        """Set workspace production_mode (`presentation`, `cinematic_3d`, or `hybrid`)."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.stencil_ops import VALID_PRODUCTION_MODES, save_plan_setup

        mode = str((payload or {}).get("production_mode") or "").strip()
        if mode not in VALID_PRODUCTION_MODES:
            return JSONResponse({"detail": f"Invalid production_mode. Choose from: {', '.join(VALID_PRODUCTION_MODES)}."}, status_code=422)

        def _save():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            saved = save_plan_setup(_planning_dir(folder, root_path), {"production_mode": mode})
            return {"ok": True, "production_mode": saved.get("production_mode")}

        return await _plan_call(_save)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/preflight")
    async def workflow_studio_plan_preflight(workspace_id: int):
        """Run Cutroom pre-flight asset, HyperFrame, Blender 3D, and duplicate-music validation."""
        from distr.core.planning import service
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.preflight import run_cutroom_preflight
        from distr.core.planning.stencil_ops import load_plan_setup

        def _check():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            ws = service.get_workspace(workspace_id)
            if ws is None:
                raise LookupError("Plan workspace not found.")
            pdir = _planning_dir(folder, root_path)
            setup = load_plan_setup(pdir)
            return run_cutroom_preflight(pdir, Path(folder), ws.get("items") or [], setup=setup)

        return await _plan_call(_check)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/blender-3d-layers/render")
    async def workflow_studio_plan_blender_3d_render(workspace_id: int, payload: dict):
        """Render (or return cached) alpha Blender 3D `.webm` + `.mov` + `poster.png` under media/blender3d/."""
        from distr.core.planning.blender_3d_layer import render_blender_3d_layer
        from distr.core.planning.iface_shots import _workspace_dirs

        body = payload or {}

        def _render():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder configured.")
            out = render_blender_3d_layer(Path(folder), body, force=bool(body.get("force")))
            out["ok"] = True
            out["url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/{out['media_path']}"
            out["poster_url"] = f"/api/workflows/studio/plan-workspaces/{workspace_id}/media-files/{out['poster_path']}"
            return out

        return await _plan_call(_render)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/storyboard-tickets")
    async def workflow_studio_plan_storyboard_tickets(workspace_id: int):
        """Return Kanban tickets and board lanes linked to storyboards in this plan workspace."""
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanLane, KanbanTicket
        from distr.core.db.workflow import PlanWorkspace

        def _load():
            with get_session() as db:
                ws = db.get(PlanWorkspace, int(workspace_id))
                if ws is None:
                    raise LookupError("Plan workspace not found.")
                board_id = int(str(ws.board_key).split(":", 1)[1]) if ":" in str(ws.board_key or "") else 0
                if not board_id:
                    return {"items": [], "lanes": []}
                lanes = (
                    db.query(KanbanLane)
                    .filter(KanbanLane.board_id == board_id)
                    .order_by(KanbanLane.position, KanbanLane.id)
                    .all()
                )
                rows = (
                    db.query(KanbanTicket, KanbanLane.name)
                    .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                    .filter(KanbanLane.board_id == board_id, KanbanTicket.merged_into_ticket_id.is_(None))
                    .all()
                )
                return {
                    "lanes": [{"id": int(ln.id), "name": ln.name} for ln in lanes],
                    "items": [
                        {
                            "ticket_id": int(t.id),
                            "title": t.title,
                            "lane_id": int(t.lane_id),
                            "lane": lane_name,
                            "source_external_id": t.source_external_id or "",
                            "source_url": t.source_url or "",
                        }
                        for t, lane_name in rows
                    ],
                }

        return await _plan_call(_load)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/storyboards/{item_id}/ticket-lane")
    async def workflow_studio_plan_storyboard_ticket_lane(workspace_id: int, item_id: int, payload: dict):
        """Move the linked Kanban ticket for a storyboard item to another lane from Cutroom."""
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanLane, KanbanTicket
        from distr.core.db.workflow import PlanWorkspace

        lane_id = int((payload or {}).get("lane_id") or 0)

        def _move():
            with get_session() as db:
                ws = db.get(PlanWorkspace, int(workspace_id))
                if ws is None:
                    raise LookupError("Plan workspace not found.")
                board_id = int(str(ws.board_key).split(":", 1)[1]) if ":" in str(ws.board_key or "") else 0
                lane = db.get(KanbanLane, lane_id)
                if lane is None or int(lane.board_id) != board_id:
                    raise ValueError("Target Kanban lane does not belong to this board.")
                ticket = (
                    db.query(KanbanTicket)
                    .join(KanbanLane, KanbanTicket.lane_id == KanbanLane.id)
                    .filter(
                        KanbanLane.board_id == board_id,
                        KanbanTicket.source_url == f"#plan-storyboard:{ws.id}:{int(item_id)}",
                    )
                    .first()
                )
                if ticket is None:
                    raise LookupError("Linked storyboard ticket not found.")
                ticket.lane_id = lane.id
                db.commit()
                return {"ticket_id": int(ticket.id), "lane_id": int(lane.id), "lane_name": lane.name}

        return await _plan_call(_move)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/cutroom-preview")
    async def cutroom_preview(workspace_id: int, payload: dict):
        from distr.core.planning import cutroom_edit, service
        import base64

        def preview():
            workspace = service.get_workspace(workspace_id)
            if not workspace:
                raise ValueError("Unknown workspace.")
            if payload.get("kind") == "voice":
                audio, actual_s, delta_s, used_provider = cutroom_edit.voice_preview_with_provider(
                    str(payload.get("text") or ""),
                    float(payload.get("duration") or 0),
                    allow_overflow=bool(payload.get("allow_overflow")),
                    provider=str(payload.get("provider") or "auto"),
                    voice_id=payload.get("voice_id"),
                    speed=float(payload.get("speed") or 1.0),
                )
                return {
                    "wav": base64.b64encode(audio).decode("ascii"),
                    "duration_s": actual_s,
                    "delta_s": delta_s,
                    "provider": used_provider,
                }
            patch = cutroom_edit.propose(payload.get("fields"), str(payload.get("instruction") or ""),
                                         payload.get("provider"), payload.get("model"), workspace)
            return {"patch": patch}

        try:
            return await asyncio.to_thread(preview)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        except Exception:
            return JSONResponse({"detail": "Preview failed. Check the selected provider and retry."}, status_code=502)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/cutroom/sound-models")
    async def workflow_studio_plan_cutroom_sound_models(workspace_id: int, kind: str | None = None):
        """List available music, SFX, and voiceover generation models with key status and cost tiers."""
        from distr.core.planning.cutroom_sound_gen import cutroom_sound_models

        return JSONResponse({"ok": True, "models": cutroom_sound_models(kind)})

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/cutroom/generate-sound")
    async def workflow_studio_plan_cutroom_generate_sound(workspace_id: int, payload: dict):
        """Generate music, SFX, or voiceover into workspace media/audio/ for Cutroom timelines."""
        from distr.core.planning.cutroom_sound_gen import generate_cutroom_sound
        from distr.core.planning.iface_shots import _workspace_dirs

        body = payload or {}

        def _run():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            prompt = str(body.get("prompt") or "").strip()
            if not prompt:
                raise ValueError("prompt is required.")
            return generate_cutroom_sound(
                folder,
                prompt=prompt,
                kind=str(body.get("kind") or "sfx"),
                duration_sec=float(body.get("duration_sec") or 8.0),
                instrumental=body.get("instrumental", True),
                style=str(body.get("style") or ""),
                voice=str(body.get("voice") or ""),
                language=str(body.get("language") or "en"),
                provider=str(body.get("provider") or ""),
                model=str(body.get("model") or ""),
                filename=body.get("filename"),
                allow_fallback=body.get("allow_fallback", True),
            )

        try:
            res = await asyncio.to_thread(_run)
            return JSONResponse(res, status_code=200 if res.get("ok") else 502)
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        except Exception as exc:
            return JSONResponse({"detail": str(exc)}, status_code=500)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/cutroom/transcribe")
    async def workflow_studio_plan_cutroom_transcribe(workspace_id: int, payload: dict):
        """Transcribe a workspace video/audio clip locally with Parakeet v3 / Whisper ONNX into WebVTT + timed lines."""
        from distr.core.planning.cutroom_audio import transcribe_media_to_vtt
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.timeline_export import _safe_media_path

        body = payload or {}

        def _run():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            pfolder = Path(folder)
            src = _safe_media_path(pfolder, body.get("media_path"))
            if not src:
                raise ValueError("Specify a valid workspace media_path to transcribe.")
            out_rel = str(body.get("vtt_rel_path") or f"captions/{src.stem}.vtt").strip().lstrip("/")
            if ".." in out_rel or "\\" in out_rel:
                raise ValueError("Invalid vtt_rel_path.")
            out_vtt = (pfolder / "media" / out_rel).resolve()
            media_root = (pfolder / "media").resolve()
            if media_root not in out_vtt.parents:
                raise ValueError("Output VTT path must stay inside media/.")
            res = transcribe_media_to_vtt(
                src,
                output_vtt_path=out_vtt,
                stt_spec=str(body.get("stt_spec") or "parakeet:v3"),
            )
            res["vtt_rel_path"] = out_rel
            return res

        try:
            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        except Exception as exc:
            return JSONResponse({"detail": str(exc)}, status_code=500)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/cutroom/ripple-voice")
    async def workflow_studio_plan_cutroom_ripple_voice(workspace_id: int, payload: dict):
        """Extend a voice slot duration and ripple downstream layers, markers, shots, and total board duration."""
        from distr.core.planning import cutroom_edit, service

        body = payload or {}

        def _run():
            item_id = int(body.get("item_id") or 0)
            layer_id = str(body.get("layer_id") or "").strip()
            new_duration_s = float(body.get("new_duration_s") or 0.0)
            if not item_id or not layer_id or new_duration_s < 0.2:
                raise ValueError("item_id, layer_id, and new_duration_s >= 0.2 are required.")
            item = service.get_item(item_id)
            if not item or int(item.get("workspace_id") or 0) != int(workspace_id):
                raise LookupError("Storyboard item not found in this workspace.")
            next_content, delta = cutroom_edit.ripple_voice_slot(
                str(item.get("content") or ""), layer_id, new_duration_s
            )
            updated = service.update_item(
                item_id,
                content=next_content,
                source="user",
                instruction=f"Rippled voice slot {layer_id} by {delta:+.2f}s",
                expected_revision=item.get("revision_count"),
                workspace_id=workspace_id,
            )
            return {"ok": True, "delta_s": delta, "item": updated}

        try:
            return JSONResponse(await asyncio.to_thread(_run))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        except Exception as exc:
            return JSONResponse({"detail": str(exc)}, status_code=500)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/ai-suggest-layers")
    async def workflow_studio_plan_ai_suggest_layers(workspace_id: int, payload: dict):
        """Suggest transcript-aligned text, widget, or HyperFrame overlays for a chapter."""
        import re as _re
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.timeline_export import _safe_media_path
        from distr.core.planning.tutorial_import import scaffold_hyperframe_composition
        from distr.core.planning.video_director import suggest_layers_from_transcript

        body = payload or {}

        def _run():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            pfolder = Path(folder)
            vtt_path = _safe_media_path(pfolder, body.get("vtt_path"))
            accent = str(body.get("accent_color") or "#f97316").strip()
            res = suggest_layers_from_transcript(
                vtt_path,
                instruction=str(body.get("instruction") or ""),
                duration_s=float(body.get("duration_s") or 30.0),
                accent_color=accent,
                use_ai=bool(body.get("use_ai")),
            )
            for ly in res.get("layers") or []:
                if ly.get("kind") == "hyperframe" and not ly.get("composition_slug"):
                    slug = _re.sub(r"[^a-z0-9-]+", "-", str(ly.get("name") or "ai-card").lower()).strip("-")[:44] or "ai-card"
                    slug = f"{slug}-{abs(hash(ly.get('id'))) % 1000}"
                    hf_dir = pfolder / "media" / "hyperframes" / slug
                    scaffold_hyperframe_composition(
                        hf_dir,
                        title=str(ly.get("name") or "Callout"),
                        subtitle=str(ly.get("text") or ""),
                        badge="AI Callout",
                        accent_color=accent,
                        duration_s=float(ly.get("duration") or 3.5),
                    )
                    ly["slug"] = slug
                    ly["composition_slug"] = slug
            return res

        return await _plan_call(_run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/continuity-qa")
    async def workflow_studio_plan_continuity_qa(workspace_id: int, payload: dict):
        """Audit loudness, blank heads, resolution, and captions across Continuous stream chapters."""
        from distr.core.db import get_session
        from distr.core.db.workflow import PlanItem, PlanWorkspace
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.video_director import audit_continuous_stream

        body = payload or {}

        def _run():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            chapters = list(body.get("chapters") or [])
            if not chapters:
                with get_session() as db:
                    ws = db.get(PlanWorkspace, int(workspace_id))
                    if ws:
                        items = (
                            db.query(PlanItem)
                            .filter(PlanItem.workspace_id == ws.id, PlanItem.item_type == "wireframe")
                            .order_by(PlanItem.sort_order, PlanItem.id)
                            .all()
                        )
                        for it in items:
                            fpath = Path(it.file_path) if it.file_path else None
                            txt = fpath.read_text(encoding="utf-8", errors="replace") if (fpath and fpath.is_file()) else (it.content or "")
                            media_m = None
                            vtt_m = None
                            src_s = 0.0
                            dur_s = 0.0
                            for ln in txt.splitlines():
                                if ln.startswith("# decisions-board-duration: "):
                                    try:
                                        dur_s = float(ln.split(":", 1)[1].strip())
                                    except Exception:
                                        pass
                                elif ln.startswith("# decisions-board-layers: "):
                                    try:
                                        for ly in json.loads(ln[len("# decisions-board-layers: "):]):
                                            if isinstance(ly, dict) and ly.get("kind") == "captions":
                                                vtt_m = ly.get("media_path")
                                    except Exception:
                                        pass
                                elif ln.startswith("# decisions-flow: "):
                                    try:
                                        nodes = json.loads(ln[len("# decisions-flow: "):]).get("nodes") or {}
                                        first_node = next(iter(nodes.values()), {})
                                        media_m = first_node.get("media_path")
                                        src_s = float(first_node.get("source_start") or 0.0)
                                    except Exception:
                                        pass
                            if media_m:
                                chapters.append({
                                    "board_id": int(it.id),
                                    "title": it.title,
                                    "media_path": media_m,
                                    "source_start": src_s,
                                    "duration_s": dur_s,
                                    "vtt_path": vtt_m or "",
                                })
            return audit_continuous_stream(
                _planning_dir(folder, root_path),
                chapters=chapters,
                project_folder=Path(folder),
                use_ai=bool(body.get("use_ai")),
            )

        return await _plan_call(_run)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/brand-kit")
    async def workflow_studio_plan_brand_kit_get(workspace_id: int):
        """Return saved brand_kit defaults from .planning/plan-setup.json."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs

        def _get():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            setup_p = _planning_dir(folder, root_path) / "plan-setup.json"
            setup = json.loads(setup_p.read_text(encoding="utf-8")) if setup_p.is_file() else {}
            kit = setup.get("brand_kit") or {
                "accent_color": "#f97316",
                "font_family": "Quicksand, Inter, system-ui, sans-serif",
                "music_volume": 0.08,
                "intro_duration_s": 4.0,
            }
            return {"ok": True, "brand_kit": kit}

        return await _plan_call(_get)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/brand-kit")
    async def workflow_studio_plan_brand_kit_save(workspace_id: int, payload: dict):
        """Save workspace brand_kit defaults."""
        from distr.core.planning.iface_shots import _planning_dir, _workspace_dirs
        from distr.core.planning.files import atomic_write

        def _save():
            folder, root_path = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            setup_p = _planning_dir(folder, root_path) / "plan-setup.json"
            setup = json.loads(setup_p.read_text(encoding="utf-8")) if setup_p.is_file() else {}
            setup["brand_kit"] = {**(setup.get("brand_kit") or {}), **(payload or {})}
            atomic_write(setup_p, json.dumps(setup, indent=2) + "\n")
            return {"ok": True, "brand_kit": setup["brand_kit"]}

        return await _plan_call(_save)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/brand-kit/apply-all")
    async def workflow_studio_plan_brand_kit_apply(workspace_id: int, payload: dict):
        """Apply brand_kit styles to every chapter HyperFrame card and music track in this workspace."""
        from distr.core.planning.iface_shots import _workspace_dirs
        from distr.core.planning.tutorial_import import apply_brand_kit

        def _apply():
            folder, _ = _workspace_dirs(workspace_id)
            if not folder:
                raise LookupError("Workspace has no project folder.")
            return apply_brand_kit(Path(folder), workspace_id, payload or {})

        return await _plan_call(_apply)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/sketch-to-pencil")
    async def workflow_studio_plan_sketch_to_pencil(workspace_id: int, payload: dict = Body(...)):
        """Compose a Double-Sided Open Pencil Side B page from sketch regions and project tokens."""
        from distr.core.planning.sketch_to_pencil import compose_sketch_to_pencil

        def _compose():
            data = payload if isinstance(payload, dict) else {}
            return compose_sketch_to_pencil(
                title=str(data.get("title") or "New Page"),
                route=str(data.get("route") or ""),
                template_name=data.get("template_name", "site-shell"),
                regions=data.get("regions") if isinstance(data.get("regions"), list) else None,
                design_tokens=data.get("design_tokens") if isinstance(data.get("design_tokens"), dict) else None,
                erd_tables=data.get("erd_tables") if isinstance(data.get("erd_tables"), dict) else None,
                sketch_ref=str(data.get("sketch_ref") or ""),
            )

        return await _plan_call(_compose)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/build-package/validate")
    async def workflow_studio_plan_build_package_validate(workspace_id: int, payload: dict = Body(...)):
        """Compile or validate a digest-pinned Send-to-Build package (fail closed)."""
        from distr.core.planning.build_package import compile_build_package, validate_build_package

        def _run():
            data = payload if isinstance(payload, dict) else {}
            pkg = data.get("package")
            if not isinstance(pkg, dict):
                pkg = compile_build_package(
                    page_id=str(data.get("page_id") or ""),
                    route=str(data.get("route") or ""),
                    parent_route=str(data.get("parent_route") or "/"),
                    roles=data.get("roles"),
                    template_name=str(data.get("template_name") or "site-shell"),
                    side_a_preserve=data.get("side_a_preserve"),
                    changes=data.get("changes"),
                    design_tokens=data.get("design_tokens"),
                    erd_bindings=data.get("erd_bindings"),
                    value_flow=data.get("value_flow"),
                    element_notes=data.get("element_notes"),
                    allowed_files=data.get("allowed_files"),
                    acceptance_tests=data.get("acceptance_tests"),
                    source_revision=str(data.get("source_revision") or ""),
                    unsaved_edits=bool(data.get("unsaved_edits")),
                )
            check = validate_build_package(
                pkg,
                expected_digest=data.get("expected_digest"),
                current_source_revision=data.get("current_source_revision"),
                known_erd_tables=set(data.get("known_erd_tables") or []),
                known_pages=set(data.get("known_pages") or []),
            )
            return {"package": pkg, "validation": check}

        return await _plan_call(_run)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/storyboards/{item_id}/ticket")
    async def workflow_studio_plan_storyboard_ticket_create(workspace_id: int, item_id: int):
        """Create or return the linked Kanban ticket for one storyboard item."""
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
        from distr.core.db.workflow import PlanItem, PlanWorkspace

        def _ensure():
            with get_session() as db:
                ws = db.get(PlanWorkspace, int(workspace_id))
                item = db.get(PlanItem, int(item_id))
                if ws is None or item is None or item.workspace_id != ws.id:
                    raise LookupError("Storyboard item not found.")
                board_id = int(str(ws.board_key).split(":", 1)[1]) if ":" in str(ws.board_key or "") else 0
                board = db.get(KanbanBoard, board_id) if board_id else None
                if board is None:
                    raise ValueError("Workspace has no linked Kanban board.")
                ext_id = f"storyboard:{ws.id}:item-{item.id}"
                existing = (
                    db.query(KanbanTicket)
                    .filter(KanbanTicket.source_provider == "plan", KanbanTicket.source_external_id == ext_id)
                    .first()
                )
                if existing is not None:
                    return {"ticket_id": int(existing.id), "title": existing.title, "source_url": existing.source_url}
                lane = (
                    db.query(KanbanLane)
                    .filter(KanbanLane.board_id == board.id)
                    .order_by(KanbanLane.position, KanbanLane.id)
                    .first()
                )
                if lane is None:
                    raise ValueError("Linked board has no lanes.")
                t = KanbanTicket(
                    lane_id=lane.id,
                    title=item.title,
                    description=f"Storyboard work ticket for {item.title}.",
                    priority="medium",
                    complexity="medium",
                    linked_project_id=ws.project_id,
                    source_provider="plan",
                    source_external_id=ext_id,
                    source_url=f"#plan-storyboard:{ws.id}:{item.id}",
                    source_label="Storyboard",
                )
                db.add(t)
                db.commit()
                db.refresh(t)
                return {"ticket_id": int(t.id), "title": t.title, "source_url": t.source_url}

        return await _plan_call(_ensure)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/media-files/{relpath:path}")
    async def workflow_studio_plan_media_file_get(workspace_id: int, relpath: str):
        """Stream an audio, video, image, SVG, VTT, or HyperFrames asset from the project's media/ folder."""
        import mimetypes
        from distr.core.planning.iface_shots import _workspace_dirs

        clean = str(relpath or "").strip().lstrip("/")
        if not clean or "\\" in clean or ".." in clean:
            return JSONResponse({"detail": "Invalid filename."}, status_code=422)
        folder, _ = _workspace_dirs(workspace_id)
        if not folder:
            return JSONResponse({"detail": "Workspace has no project folder."}, status_code=404)
        media_root = (Path(folder) / "media").resolve()
        target = (media_root / clean).resolve()
        if media_root not in target.parents or not target.is_file():
            return JSONResponse({"detail": "Media file not found."}, status_code=404)
        ext_mimes = {
            ".vtt": "text/vtt; charset=utf-8",
            ".svg": "image/svg+xml",
            ".html": "text/html; charset=utf-8",
            ".woff2": "font/woff2",
            ".webm": "video/webm",
            ".mov": "video/quicktime",
            ".blend": "application/octet-stream",
        }
        mime = ext_mimes.get(target.suffix.lower()) or mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        headers = {"X-Content-Type-Options": "nosniff"}
        suf = target.suffix.lower()
        if suf == ".svg":
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'; style-src 'unsafe-inline'; img-src data:"
        elif suf == ".html":
            headers["Content-Security-Policy"] = "sandbox allow-scripts; default-src 'self' 'unsafe-inline' data: blob:"
        return FileResponse(target, media_type=mime, content_disposition_type="inline", headers=headers)

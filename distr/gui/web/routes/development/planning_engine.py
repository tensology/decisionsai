"""HTTP boundary for the Self-Improving Planning Engine.

Additive endpoints mounted under ``/workflows/studio/plan-workspaces/{workspace_id}/engine/...``
so existing Planning, Kanban, Development thread, and ticket APIs remain untouched.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import Depends, Query
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from distr.gui.web.security import require_internal_token_dependency

logger = logging.getLogger(__name__)
_GUARD = [Depends(require_internal_token_dependency)]


class EngineDslPutRequest(BaseModel):
    dsl_source: str = Field(min_length=1, max_length=250_000)
    expected_revision: int | None = Field(default=None, ge=0)
    dry_run: bool = False


class EnginePatchRequest(BaseModel):
    action: str = Field(min_length=1, max_length=64)
    expected_revision: int | None = Field(default=None, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)


class EngineCompileRequest(BaseModel):
    commit_to_kanban: bool = False


class EngineSwarmDispatchRequest(BaseModel):
    dry_run: bool = True
    max_workers: int = Field(default=4, ge=1, le=16)
    create_threads: bool = True


class EngineReviewRequest(BaseModel):
    contract_key: str = Field(min_length=1, max_length=160)
    opt_in: bool = False
    file_correction_ticket: bool = True
    built_output: dict[str, Any] = Field(default_factory=dict)


async def _engine_call(fn, *args, **kwargs):
    from distr.core.planning.engine.dsl import DslParseError, PlanValidationError
    from distr.core.planning.engine.store import PlanRevisionConflictError

    try:
        return JSONResponse(await asyncio.to_thread(fn, *args, **kwargs))
    except LookupError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=404)
    except PlanRevisionConflictError as exc:
        return JSONResponse({"detail": str(exc), "code": "revision_conflict"}, status_code=409)
    except PlanValidationError as exc:
        return JSONResponse(
            {
                "detail": str(exc),
                "code": "validation_error",
                "issues": [i.as_dict() for i in exc.issues],
            },
            status_code=422,
        )
    except DslParseError as exc:
        return JSONResponse(
            {"detail": str(exc), "code": "dsl_parse_error", "line": exc.line},
            status_code=422,
        )
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=422)
    except Exception:
        logger.exception("Planning engine operation failed")
        return JSONResponse({"detail": "Planning engine operation failed."}, status_code=500)


def _get_engine_state(workspace_id: int) -> dict[str, Any]:
    from distr.core.planning.engine.dsl import DEFAULT_STARTER_DSL, validate_plan_spec
    from distr.core.planning.engine.graph import build_page_graph
    from distr.core.planning.engine.store import load_plan_spec
    from distr.core.planning.engine.telemetry import get_engine_telemetry

    spec, revision, dsl_source = load_plan_spec(workspace_id)
    if spec is None:
        return {
            "workspace_id": int(workspace_id),
            "initialized": False,
            "revision": 0,
            "dsl_source": DEFAULT_STARTER_DSL,
            "spec": None,
            "graph": None,
            "issues": [],
            "telemetry": get_engine_telemetry(workspace_id),
        }
    return {
        "workspace_id": int(workspace_id),
        "initialized": True,
        "revision": revision,
        "dsl_source": dsl_source,
        "spec": spec.as_dict(),
        "graph": build_page_graph(spec),
        "issues": [i.as_dict() for i in validate_plan_spec(spec)],
        "telemetry": get_engine_telemetry(workspace_id),
    }


def _get_graph(workspace_id: int) -> dict[str, Any]:
    from distr.core.planning.engine.graph import build_page_graph
    from distr.core.planning.engine.store import load_plan_spec

    spec, revision, _ = load_plan_spec(workspace_id)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")
    graph = build_page_graph(spec)
    graph["workspace_id"] = int(workspace_id)
    graph["revision"] = revision
    return graph


def _get_node_drilldown(workspace_id: int, page_key: str) -> dict[str, Any]:
    from distr.core.planning.engine.graph import drill_down_node
    from distr.core.planning.engine.store import load_plan_spec

    spec, revision, _ = load_plan_spec(workspace_id)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")
    detail = drill_down_node(spec, page_key)
    detail["workspace_id"] = int(workspace_id)
    detail["revision"] = revision
    return detail


def _list_contracts(workspace_id: int) -> dict[str, Any]:
    from distr.core.db import engine as default_engine, get_session
    from distr.core.db.planning_engine import PlanTicketContract, ensure_planning_engine_tables

    ensure_planning_engine_tables(default_engine)
    with get_session() as db:
        rows = (
            db.query(PlanTicketContract)
            .filter(PlanTicketContract.workspace_id == int(workspace_id))
            .order_by(PlanTicketContract.wave_index, PlanTicketContract.id)
            .all()
        )
        items = [
            {
                "contract_key": r.contract_key,
                "page_key": r.page_key,
                "kind": r.kind,
                "title": r.title,
                "wave_index": int(r.wave_index),
                "complexity": r.complexity,
                "status": r.status,
                "review_status": r.review_status,
                "kanban_ticket_id": r.kanban_ticket_id,
                "development_chat_id": r.development_chat_id,
                "depends_on": json.loads(r.depends_on_json or "[]"),
                "file_targets": json.loads(r.file_targets_json or "[]"),
                "acceptance_criteria": json.loads(r.acceptance_criteria_json or "[]"),
                "validation_steps": json.loads(r.validation_steps_json or "[]"),
                "routing": json.loads(r.routing_json or "{}"),
            }
            for r in rows
        ]
    return {"workspace_id": int(workspace_id), "contracts": items}


def _preview_page(workspace_id: int, page_key: str, state: str) -> dict[str, Any]:
    from distr.core.planning.engine.renderer import render_page_html, render_page_to_scene
    from distr.core.planning.engine.store import load_plan_spec

    spec, revision, _ = load_plan_spec(workspace_id)
    if spec is None:
        raise LookupError(f"No planning engine spec exists for workspace {workspace_id}.")
    rendered = render_page_html(spec, page_key, state=state)
    rendered["scene"] = render_page_to_scene(spec, page_key)
    rendered["revision"] = revision
    return rendered


def register_routes(router, templates):
    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/state", dependencies=_GUARD)
    async def planning_engine_state(workspace_id: int):
        return await _engine_call(_get_engine_state, workspace_id)

    @router.put("/workflows/studio/plan-workspaces/{workspace_id}/engine/dsl", dependencies=_GUARD)
    async def planning_engine_put_dsl(workspace_id: int, body: EngineDslPutRequest):
        from distr.core.planning.engine.store import save_plan_dsl

        return await _engine_call(
            save_plan_dsl,
            workspace_id,
            body.dsl_source,
            expected_revision=body.expected_revision,
            dry_run=body.dry_run,
        )

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/engine/patch", dependencies=_GUARD)
    async def planning_engine_patch(workspace_id: int, body: EnginePatchRequest):
        from distr.core.planning.engine.store import apply_plan_patch

        mutation = dict(body.payload)
        mutation["action"] = body.action
        return await _engine_call(
            apply_plan_patch,
            workspace_id,
            mutation,
            expected_revision=body.expected_revision,
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/graph", dependencies=_GUARD)
    async def planning_engine_graph(workspace_id: int):
        return await _engine_call(_get_graph, workspace_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/graph/node/{page_key}", dependencies=_GUARD)
    async def planning_engine_node(workspace_id: int, page_key: str):
        return await _engine_call(_get_node_drilldown, workspace_id, page_key)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/engine/compile", dependencies=_GUARD)
    async def planning_engine_compile(workspace_id: int, body: EngineCompileRequest):
        from distr.core.planning.engine.compiler import persist_and_commit_contracts

        return await _engine_call(
            persist_and_commit_contracts,
            workspace_id,
            commit_to_kanban=body.commit_to_kanban,
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/contracts", dependencies=_GUARD)
    async def planning_engine_contracts(workspace_id: int):
        return await _engine_call(_list_contracts, workspace_id)

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/contracts/{contract_key}/context", dependencies=_GUARD)
    async def planning_engine_contract_context(workspace_id: int, contract_key: str):
        from distr.core.planning.engine.orchestrator import inspect_plan_context

        return await _engine_call(inspect_plan_context, workspace_id, contract_key)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/engine/swarm/dispatch", dependencies=_GUARD)
    async def planning_engine_swarm_dispatch(workspace_id: int, body: EngineSwarmDispatchRequest):
        from distr.core.planning.engine.orchestrator import dispatch_plan_swarm

        return await _engine_call(
            dispatch_plan_swarm,
            workspace_id,
            dry_run=body.dry_run,
            max_workers=body.max_workers,
            create_threads=body.create_threads,
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/swarm/runs", dependencies=_GUARD)
    async def planning_engine_swarm_runs(workspace_id: int, limit: int = Query(default=20, ge=1, le=100)):
        from distr.core.planning.engine.orchestrator import list_swarm_runs

        return await _engine_call(lambda: {"workspace_id": workspace_id, "runs": list_swarm_runs(workspace_id, limit=limit)})

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/preview/{page_key}", dependencies=_GUARD)
    async def planning_engine_preview(
        workspace_id: int,
        page_key: str,
        state: str = Query(default="default"),
        format: str = Query(default="json"),
    ):
        if format == "html":
            try:
                data = await asyncio.to_thread(_preview_page, workspace_id, page_key, state)
                return HTMLResponse(data["html"])
            except LookupError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=404)
        return await _engine_call(_preview_page, workspace_id, page_key, state)

    @router.post("/workflows/studio/plan-workspaces/{workspace_id}/engine/review", dependencies=_GUARD)
    async def planning_engine_review(workspace_id: int, body: EngineReviewRequest):
        from distr.core.planning.engine.reviewer import run_cross_model_review

        return await _engine_call(
            run_cross_model_review,
            workspace_id,
            body.contract_key,
            body.built_output,
            opt_in=body.opt_in,
            file_correction_ticket=body.file_correction_ticket,
        )

    @router.get("/workflows/studio/plan-workspaces/{workspace_id}/engine/telemetry", dependencies=_GUARD)
    async def planning_engine_telemetry(workspace_id: int):
        from distr.core.planning.engine.telemetry import get_engine_telemetry

        return await _engine_call(get_engine_telemetry, workspace_id)

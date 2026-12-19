"""API routes for saving, listing, and safely replaying deterministic desktop routines."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from distr.core.desktop_routines import RoutineStore, replay_routine
from distr.core.paths import DB_DIR
from distr.core.safety.computer_gate import SafetyGate


class RoutineCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    commands: List[str] = Field(..., min_length=1)
    app: str = ""
    description: str = ""


class RoutineReplayRequest(BaseModel):
    dry_run: bool = True
    confirmations: bool = True


def _store() -> RoutineStore:
    return RoutineStore(Path(DB_DIR) / "desktop_routines")


def create_routines_router() -> APIRouter:
    router = APIRouter(prefix="/routines", tags=["routines"])

    @router.get("")
    async def list_routines():
        items = [r.to_dict() for r in _store().list_all()]
        return JSONResponse({"routines": items})

    @router.post("")
    async def create_routine(body: RoutineCreateRequest):
        try:
            saved = _store().save(
                body.name,
                body.commands,
                app=body.app,
                description=body.description,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"success": True, "routine": saved.to_dict()})

    @router.post("/{slug}/replay")
    async def replay_saved_routine(slug: str, body: Optional[RoutineReplayRequest] = None):
        req = body or RoutineReplayRequest()
        routine = _store().load(slug)
        if routine is None:
            raise HTTPException(status_code=404, detail=f"Routine {slug!r} not found")

        gate = SafetyGate(
            mode="dry-run" if req.dry_run else "drive",
            confirmations=req.confirmations,
        )

        async def _exec(cmd):
            if req.dry_run:
                return
            if cmd.verb == "wait":
                import asyncio

                ms = float(cmd.args.get("ms") or 0)
                if ms > 0:
                    await asyncio.sleep(min(30.0, ms / 1000.0))
                return
            if cmd.verb in ("done", "say", "clear"):
                return
            from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool

            call_sidecar_tool(cmd.verb, dict(cmd.args), owner=f"routine:{routine.slug}")

        results = await replay_routine(routine, gate=gate, executor=_exec, owner=f"routine:{routine.slug}")
        return JSONResponse(
            {
                "success": True,
                "slug": routine.slug,
                "dry_run": req.dry_run,
                "steps": [
                    {
                        "line": r.line,
                        "decision": r.verdict.decision,
                        "reason": r.verdict.reason,
                        "would_ask_in_dry_run": r.verdict.would_ask_in_dry_run,
                        "executed": r.executed,
                    }
                    for r in results
                ],
            }
        )

    return router

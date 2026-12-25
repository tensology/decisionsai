"""Harness panel routes: `/api/harness/panel`, propose/execute actions (confirm-gated)."""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/api/harness", tags=["harness"])


class ActionRequest(BaseModel):
    params: dict[str, Any] = {}
    dry_run: bool = False
    token: Optional[str] = None


@router.get("/panel")
async def harness_panel(root: str | None = None):
    from distr.core.harness.panel import panel_data

    return panel_data(root)


@router.post("/actions/{action}/propose")
async def harness_action_propose(action: str, body: ActionRequest | None = None):
    from distr.core.harness.panel import action_plan, propose_panel_action

    body = body or ActionRequest()
    if body.dry_run:
        try:
            return action_plan(action, body.params)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
    try:
        return propose_panel_action(action, body.params)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/actions/{action}/execute")
async def harness_action_execute(action: str, body: ActionRequest | None = None):
    from distr.core.harness.panel import execute_panel_action
    from distr.core.trust.propose_confirm import ProposeConfirmError

    body = body or ActionRequest()
    if body.dry_run:
        return {"ok": True, "dry_run": True, "action": action, "executed": False}
    if not body.token:
        raise HTTPException(409, "confirmation_token_required")
    try:
        return execute_panel_action(action, body.params, body.token)
    except ProposeConfirmError as exc:
        raise HTTPException(409, exc.code)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"action_failed: {str(exc)[:200]}")

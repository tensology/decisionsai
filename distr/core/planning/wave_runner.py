"""Conflict-free Batch-of-3 Wave Runner for DecisionsAI Planning -> Development execution.

Takes component-level tickets from ``plan_tickets.py``, groups them into
non-conflicting waves of up to 3 tickets, assigns complexity-based model tiers
(``fast`` for mechanical scaffolding, ``strong`` for polish/shell/complex UI),
and tracks per-ticket actionable step chunks so the Orchestrator and Development
UI can execute and monitor waves end to end.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable

from distr.core.planning.plan_tickets import batch_tickets_non_conflicting

DEFAULT_BATCH_SIZE = 3

MODEL_TIER_ROUTES = {
    "fast": {"tier": "fast", "skills": ["completion-protocol"]},
    "strong": {"tier": "strong", "skills": ["ui-ux-system", "completion-protocol"]},
}


def model_route_for_tier(tier: str) -> dict[str, Any]:
    """Return the model tier and skill pack for a ticket's complexity tier."""
    return dict(MODEL_TIER_ROUTES.get(str(tier or "fast").lower(), MODEL_TIER_ROUTES["fast"]))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class WaveRunPlan:
    workspace_id: int
    batch_size: int = DEFAULT_BATCH_SIZE
    created_at: str = field(default_factory=_utc_now)
    waves: list[dict[str, Any]] = field(default_factory=list)
    status: str = "planned"  # planned | running | completed | failed

    def as_dict(self) -> dict[str, Any]:
        total_tickets = sum(len(w.get("tickets") or []) for w in self.waves)
        done_tickets = sum(
            1
            for w in self.waves
            for t in (w.get("tickets") or [])
            if t.get("status") == "done"
        )
        return {
            "workspace_id": self.workspace_id,
            "batch_size": self.batch_size,
            "status": self.status,
            "created_at": self.created_at,
            "total_waves": len(self.waves),
            "total_tickets": total_tickets,
            "done_tickets": done_tickets,
            "waves": self.waves,
        }


_ACTIVE_WAVE_PLANS: dict[int, WaveRunPlan] = {}


def _save_wave_plan_db(plan: WaveRunPlan) -> None:
    try:
        import json as _json
        from sqlalchemy import text
        from distr.core.db import get_session

        with get_session() as db:
            db.execute(text(
                "CREATE TABLE IF NOT EXISTS plan_wave_runs ("
                "workspace_id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
            ))
            db.execute(
                text(
                    "INSERT INTO plan_wave_runs (workspace_id, payload, updated_at) "
                    "VALUES (:ws, :payload, :updated) "
                    "ON CONFLICT(workspace_id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at"
                ),
                {"ws": int(plan.workspace_id), "payload": _json.dumps(plan.as_dict()), "updated": _utc_now()},
            )
            db.commit()
    except Exception:
        pass


def _load_wave_plan_db(workspace_id: int) -> WaveRunPlan | None:
    try:
        import json as _json
        from sqlalchemy import text
        from distr.core.db import get_session

        with get_session() as db:
            db.execute(text(
                "CREATE TABLE IF NOT EXISTS plan_wave_runs ("
                "workspace_id INTEGER PRIMARY KEY, payload TEXT NOT NULL, updated_at TEXT NOT NULL)"
            ))
            row = db.execute(
                text("SELECT payload FROM plan_wave_runs WHERE workspace_id = :ws"),
                {"ws": int(workspace_id)},
            ).fetchone()
            if not row or not row[0]:
                return None
            data = _json.loads(row[0])
            return WaveRunPlan(
                workspace_id=int(data.get("workspace_id") or workspace_id),
                batch_size=int(data.get("batch_size") or DEFAULT_BATCH_SIZE),
                created_at=str(data.get("created_at") or _utc_now()),
                waves=list(data.get("waves") or []),
                status=str(data.get("status") or "planned"),
            )
    except Exception:
        return None


def build_wave_plan(
    workspace_id: int,
    tickets: Iterable[dict[str, Any]],
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Build and store a conflict-free wave plan for a workspace."""
    waves = batch_tickets_non_conflicting(tickets, batch_size=batch_size)
    for w in waves:
        w["status"] = "pending"
        for idx, t in enumerate(w.get("tickets") or [], start=1):
            t.setdefault("ticket_key", f"W{w['wave']}-T{idx}")
            t["status"] = "pending"
    plan = WaveRunPlan(workspace_id=int(workspace_id), batch_size=max(1, int(batch_size or DEFAULT_BATCH_SIZE)), waves=waves)
    _ACTIVE_WAVE_PLANS[int(workspace_id)] = plan
    _save_wave_plan_db(plan)
    return plan.as_dict()


def get_wave_plan(workspace_id: int) -> dict[str, Any] | None:
    plan = _ACTIVE_WAVE_PLANS.get(int(workspace_id))
    if plan is None:
        plan = _load_wave_plan_db(workspace_id)
        if plan is not None:
            _ACTIVE_WAVE_PLANS[int(workspace_id)] = plan
    return plan.as_dict() if plan else None


def advance_ticket_step(
    workspace_id: int,
    ticket_key: str,
    step_index: int,
    status: str,
) -> dict[str, Any] | None:
    """Update a single chunk step status on a ticket and roll up ticket/wave status."""
    plan = _ACTIVE_WAVE_PLANS.get(int(workspace_id))
    if not plan:
        return None
    valid = {"pending", "in_progress", "done", "failed"}
    st = status if status in valid else "pending"
    for w in plan.waves:
        for t in w.get("tickets") or []:
            if t.get("ticket_key") == ticket_key:
                steps = t.get("steps") or []
                if 0 <= step_index < len(steps):
                    steps[step_index]["status"] = st
                if steps and all(s.get("status") == "done" for s in steps):
                    t["status"] = "done"
                elif any(s.get("status") == "failed" for s in steps):
                    t["status"] = "failed"
                elif any(s.get("status") in ("in_progress", "done") for s in steps):
                    t["status"] = "in_progress"
        t_statuses = [t.get("status") for t in (w.get("tickets") or [])]
        if t_statuses and all(s == "done" for s in t_statuses):
            w["status"] = "done"
        elif any(s == "failed" for s in t_statuses):
            w["status"] = "failed"
        elif any(s in ("in_progress", "done") for s in t_statuses):
            w["status"] = "running"
    w_statuses = [w.get("status") for w in plan.waves]
    if w_statuses and all(s == "done" for s in w_statuses):
        plan.status = "completed"
    elif any(s == "failed" for s in w_statuses):
        plan.status = "failed"
    elif any(s in ("running", "done") for s in w_statuses):
        plan.status = "running"
    _save_wave_plan_db(plan)
    return plan.as_dict()


async def execute_next_wave(
    workspace_id: int,
    dispatch_ticket: Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Execute the next pending wave (up to 3 non-conflicting tickets concurrently)."""
    plan = _ACTIVE_WAVE_PLANS.get(int(workspace_id))
    if not plan:
        raise LookupError("No wave plan found for this workspace. Call /waves/plan first.")
    wave = next((w for w in plan.waves if w.get("status") == "pending"), None)
    if not wave:
        return plan.as_dict()

    wave["status"] = "running"
    plan.status = "running"

    async def _run_one(ticket: dict[str, Any]) -> None:
        key = str(ticket.get("ticket_key") or "")
        route = model_route_for_tier(str(ticket.get("model_tier") or "fast"))
        ticket["route"] = route
        steps = ticket.get("steps") or []
        try:
            for idx in range(len(steps)):
                advance_ticket_step(workspace_id, key, idx, "in_progress")
                if dispatch_ticket is not None and idx == 1:
                    result = await dispatch_ticket(ticket, route)
                    ticket["result"] = result
                advance_ticket_step(workspace_id, key, idx, "done")
        except Exception as exc:
            ticket["error"] = str(exc)
            advance_ticket_step(workspace_id, key, 0, "failed")

    await asyncio.gather(*[_run_one(t) for t in (wave.get("tickets") or [])])
    return plan.as_dict()


async def dispatch_to_development_thread(
    workspace_id: int,
    ticket: dict[str, Any],
    route: dict[str, Any],
) -> dict[str, Any]:
    """Create a real Development thread for a wave ticket with its chunked steps and model tier."""
    def _create_thread() -> dict[str, Any]:
        from distr.core.db import Chat, Message, get_session
        from distr.core.db.workflow import PlanWorkspace
        import json as _json

        with get_session() as db:
            ws = db.get(PlanWorkspace, int(workspace_id))
            project_id = getattr(ws, "project_id", None) if ws else None
            title = str(ticket.get("title") or f"{ticket.get('page', 'page')}: {ticket.get('component', 'component')}")[:140]
            steps_md = "\n".join(f"- [ ] {s.get('title')}" for s in (ticket.get("steps") or []))
            prompt = (
                f"{title}\n\n"
                f"Model tier: {route.get('tier', 'fast')}\n"
                f"Skills: {', '.join(route.get('skills') or [])}\n\n"
                f"{ticket.get('body') or ''}\n\n"
                f"Checklist:\n{steps_md}"
            ).strip()
            chat = Chat(
                title=title,
                project_id=project_id,
                autonomy_level="development",
                params=_json.dumps({
                    "wave_workspace_id": int(workspace_id),
                    "ticket_key": ticket.get("ticket_key"),
                    "model_tier": route.get("tier", "fast"),
                    "skills": route.get("skills") or [],
                }),
            )
            db.add(chat)
            db.flush()
            db.add(Message(chat_id=chat.id, role="user", content=prompt))
            db.commit()
            return {"thread_id": int(chat.id), "title": title, "model_tier": route.get("tier", "fast")}

    return await asyncio.to_thread(_create_thread)



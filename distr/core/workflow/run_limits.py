"""Resolve the round, stale-progress and hard limits for one run."""

from dataclasses import dataclass, field, asdict
import json
from collections.abc import Mapping
from contextlib import nullcontext


RUN_STALE_WINDOW_S = 300
TOOL_ROUNDS_MAX = 40
TOOL_ROUNDS_MAX_IMPLEMENT_UI = 60
TOOL_ROUNDS_MAX_VERIFY_DEPLOY = 80
RUN_HARD_CEILING_S = 1800
RUN_HARD_CEILING_DEPLOY_S = 3600


@dataclass(frozen=True)
class RunLimits:
    stale_seconds: int
    tool_rounds: int
    hard_seconds: int
    sources: dict[str, str] = field(default_factory=dict, compare=False)


def resolve_run_limits(*, verification=False, deploy=False, ticket=None, run=None, step=None):
    """Resolve each value independently: per-step, then per-run, then per-ticket, then default."""
    ticket = {} if ticket is None else ticket
    run = {} if run is None else run
    step = {} if step is None else step
    if not isinstance(ticket, Mapping) or not isinstance(run, Mapping) or not isinstance(step, Mapping):
        raise ValueError("Run limit overrides must be a mapping.")
    rounds_key = "TOOL_ROUNDS_MAX_VERIFY_DEPLOY" if verification or deploy else "TOOL_ROUNDS_MAX"
    hard_key = "RUN_HARD_CEILING_DEPLOY_S" if deploy else "RUN_HARD_CEILING_S"

    sources = {}

    def resolve(key, default):
        values = [settings[key] for settings in (ticket, run, step) if key in settings]
        if any(type(value) is not int or value <= 0 for value in values):
            raise ValueError(f"{key} must be a positive integer.")
        sources[key] = (
            "step" if key in step else "run" if key in run else "ticket" if key in ticket else "default"
        )
        if key in step:
            return step[key]
        if key in run:
            return run[key]
        return ticket.get(key, default)

    return RunLimits(
        stale_seconds=resolve("RUN_STALE_WINDOW_S", RUN_STALE_WINDOW_S),
        tool_rounds=resolve(rounds_key, TOOL_ROUNDS_MAX_VERIFY_DEPLOY if verification or deploy else TOOL_ROUNDS_MAX),
        hard_seconds=resolve(hard_key, RUN_HARD_CEILING_DEPLOY_S if deploy else RUN_HARD_CEILING_S),
        sources=sources,
    )


def _mapping(raw):
    if isinstance(raw, Mapping):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def run_limits_for_chat(chat_id):
    """Read the policy attached to this Development ticket and its active workflow run."""
    return run_limits_for_scope(chat_id=chat_id)


_VERIFY_STEP_ROLES = {
    "review",
    "validation",
    "verify",
    "final_polish",
    "implement",
    "implementation",
    "build",
    "correct",
    "correction",
    "fix",
}


def _extract_step_limits(raw_limits, *, step_id=None, step_role=None):
    if not isinstance(raw_limits, Mapping):
        return {}
    merged = {}
    role_key = str(step_role or "").strip().lower()
    if role_key and isinstance(raw_limits.get("by_role"), Mapping):
        role_cfg = raw_limits["by_role"].get(role_key)
        if isinstance(role_cfg, Mapping):
            merged.update(role_cfg)
    if step_id is not None and isinstance(raw_limits.get("steps"), Mapping):
        step_cfg = raw_limits["steps"].get(str(step_id))
        if isinstance(step_cfg, Mapping):
            merged.update(step_cfg)
    return merged


def run_limits_for_scope(*, chat_id=None, ticket_id=None, run_id=None, step_id=None, step_role=None, session=None):
    if not any((chat_id, ticket_id, run_id)):
        return resolve_run_limits(verification=str(step_role or "").strip().lower() in _VERIFY_STEP_ROLES)
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun, DevelopmentWorkItem

    with (nullcontext(session) if session is not None else get_session()) as db:
        active = db.get(AutoWorkflowRun, int(run_id)) if run_id else ((
            db.query(AutoWorkflowRun).filter_by(chat_id=int(chat_id))
            .filter(AutoWorkflowRun.status.in_(("initializing", "queued", "running", "waiting", "paused")),
                    AutoWorkflowRun.completed_at.is_(None))
            .order_by(AutoWorkflowRun.id.desc()).first()
        ) if chat_id else None)
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=int(chat_id)).first() if chat_id and not ticket_id else None
        ticket_id = ticket_id or (active.ticket_id if active else None) or (item.local_ticket_id if item else None)
        ticket = db.get(KanbanTicket, ticket_id) if ticket_id else None
        ticket_data = _mapping(ticket.context_notes) if ticket else {}
        run_data = _mapping(active.run_data) if active else {}
        effective_step_id = step_id if step_id is not None else (active.current_step_id if active else None)
        effective_role = str(step_role or "").strip().lower()
        contracts = [_mapping(data.get("run_contract")) for data in (ticket_data, run_data)]
        is_ui_slice = any(
            bool(
                contract.get("ui_slice")
                or contract.get("ui_surface")
                or contract.get("ui_acceptance_contract")
            )
            for contract in contracts
        )
        step_overrides = {}
        if effective_role in {"implement", "implementation"} and is_ui_slice:
            step_overrides["TOOL_ROUNDS_MAX"] = TOOL_ROUNDS_MAX_IMPLEMENT_UI
            step_overrides["TOOL_ROUNDS_MAX_VERIFY_DEPLOY"] = TOOL_ROUNDS_MAX_IMPLEMENT_UI
        step_overrides.update(_extract_step_limits(ticket_data.get("run_limits"), step_id=effective_step_id, step_role=effective_role))
        step_overrides.update(_extract_step_limits(run_data.get("run_limits"), step_id=effective_step_id, step_role=effective_role))
        limits = resolve_run_limits(
            verification=(
                effective_role in _VERIFY_STEP_ROLES
                or any(contract.get("verification") is True or contract.get("defect") is True
                       or contract.get("G2b") is True or contract.get("G2c") is True
                       for contract in contracts)
            ),
            deploy=any(contract.get("deploy") is True for contract in contracts),
            ticket=ticket_data.get("run_limits"),
            run=run_data.get("run_limits"),
            step=step_overrides or None,
        )
        if active and run_data.get("resolved_run_limits") != asdict(limits):
            run_data["resolved_run_limits"] = asdict(limits)
            active.run_data = json.dumps(run_data)
            if session is None:
                db.commit()
        return limits

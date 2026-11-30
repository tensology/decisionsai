"""Resolve the round, stale-progress and hard limits for one run."""

from dataclasses import dataclass, field, asdict
import json
from collections.abc import Mapping
from contextlib import nullcontext


RUN_STALE_WINDOW_S = 300
TOOL_ROUNDS_MAX = 40
TOOL_ROUNDS_MAX_VERIFY_DEPLOY = 80
RUN_HARD_CEILING_S = 1800
RUN_HARD_CEILING_DEPLOY_S = 3600


@dataclass(frozen=True)
class RunLimits:
    stale_seconds: int
    tool_rounds: int
    hard_seconds: int
    sources: dict[str, str] = field(default_factory=dict, compare=False)


def resolve_run_limits(*, verification=False, deploy=False, ticket=None, run=None):
    """Resolve each value independently: per-run, then per-ticket, then default."""
    ticket = {} if ticket is None else ticket
    run = {} if run is None else run
    if not isinstance(ticket, Mapping) or not isinstance(run, Mapping):
        raise ValueError("Run limit overrides must be a mapping.")
    rounds_key = "TOOL_ROUNDS_MAX_VERIFY_DEPLOY" if verification or deploy else "TOOL_ROUNDS_MAX"
    hard_key = "RUN_HARD_CEILING_DEPLOY_S" if deploy else "RUN_HARD_CEILING_S"

    sources = {}

    def resolve(key, default):
        values = [settings[key] for settings in (ticket, run) if key in settings]
        if any(type(value) is not int or value <= 0 for value in values):
            raise ValueError(f"{key} must be a positive integer.")
        sources[key] = "run" if key in run else "ticket" if key in ticket else "default"
        return run[key] if key in run else ticket.get(key, default)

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


def run_limits_for_scope(*, chat_id=None, ticket_id=None, run_id=None, session=None):
    if not any((chat_id, ticket_id, run_id)):
        return resolve_run_limits()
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
        contracts = [_mapping(data.get("run_contract")) for data in (ticket_data, run_data)]
        limits = resolve_run_limits(
            verification=any(contract.get("verification") is True or contract.get("defect") is True
                             or contract.get("G2b") is True or contract.get("G2c") is True
                             for contract in contracts),
            deploy=any(contract.get("deploy") is True for contract in contracts),
            ticket=ticket_data.get("run_limits"), run=run_data.get("run_limits"),
        )
        if active and run_data.get("resolved_run_limits") != asdict(limits):
            run_data["resolved_run_limits"] = asdict(limits)
            active.run_data = json.dumps(run_data)
            if session is None:
                db.commit()
        return limits

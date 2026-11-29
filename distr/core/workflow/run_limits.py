"""Resolve the round, stale-progress and hard limits for one run."""

from dataclasses import dataclass
import json
from collections.abc import Mapping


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


def resolve_run_limits(*, verification=False, deploy=False, ticket=None, run=None):
    """Use explicit ticket or run values. Reject conflicting values until precedence is decided."""
    ticket = {} if ticket is None else ticket
    run = {} if run is None else run
    if not isinstance(ticket, Mapping) or not isinstance(run, Mapping):
        raise ValueError("Run limit overrides must be a mapping.")
    rounds_key = "TOOL_ROUNDS_MAX_VERIFY_DEPLOY" if verification or deploy else "TOOL_ROUNDS_MAX"
    hard_key = "RUN_HARD_CEILING_DEPLOY_S" if deploy else "RUN_HARD_CEILING_S"

    def resolve(key, default):
        values = [settings[key] for settings in (ticket, run) if key in settings]
        if any(type(value) is not int or value <= 0 for value in values):
            raise ValueError(f"{key} must be a positive integer.")
        if len(set(values)) > 1:
            raise ValueError(f"The ticket and run specify different values for {key}.")
        return values[0] if values else default

    return RunLimits(
        stale_seconds=resolve("RUN_STALE_WINDOW_S", RUN_STALE_WINDOW_S),
        tool_rounds=resolve(rounds_key, TOOL_ROUNDS_MAX_VERIFY_DEPLOY if verification or deploy else TOOL_ROUNDS_MAX),
        hard_seconds=resolve(hard_key, RUN_HARD_CEILING_DEPLOY_S if deploy else RUN_HARD_CEILING_S),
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


def run_limits_for_scope(*, chat_id=None, ticket_id=None, run_id=None):
    if not any((chat_id, ticket_id, run_id)):
        return resolve_run_limits()
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.workflow import AutoWorkflowRun, DevelopmentWorkItem

    with get_session() as db:
        active = db.get(AutoWorkflowRun, int(run_id)) if run_id else (
            db.query(AutoWorkflowRun).filter_by(chat_id=int(chat_id))
            .filter(AutoWorkflowRun.status.in_(("initializing", "queued", "running", "waiting", "paused")),
                    AutoWorkflowRun.completed_at.is_(None))
            .order_by(AutoWorkflowRun.id.desc()).first()
        ) if chat_id else None
        item = db.query(DevelopmentWorkItem).filter_by(chat_id=int(chat_id)).first() if chat_id and not ticket_id else None
        ticket_id = ticket_id or (active.ticket_id if active else None) or (item.local_ticket_id if item else None)
        ticket = db.get(KanbanTicket, ticket_id) if ticket_id else None
        ticket_data = _mapping(ticket.context_notes) if ticket else {}
        run_data = _mapping(active.run_data) if active else {}
    contracts = [_mapping(data.get("run_contract")) for data in (ticket_data, run_data)]
    return resolve_run_limits(
        verification=any(contract.get("verification") is True or contract.get("defect") is True
                         for contract in contracts),
        deploy=any(contract.get("deploy") is True for contract in contracts),
        ticket=ticket_data.get("run_limits"), run=run_data.get("run_limits"),
    )

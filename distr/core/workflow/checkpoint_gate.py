"""Detect and repair workflow runs that are waiting at a human checkpoint gate.

A run is created as ``running`` while it initializes. Entering ``run_briefing`` or
``step_review`` is supposed to store ``waiting``. Concurrent writers (heartbeat
health annotations with ``expire_on_commit=False``, or a stale session that loaded
the row as ``running``) can persist ``status='running'`` after the gate is open.
Continue, reissue-interaction, route approval, Telegram, and the thread UI then
refuse the run, which deadlocks the owner at the gate.
"""

from __future__ import annotations

import json
from typing import Any

CHECKPOINT_APPROVAL_KINDS = frozenset(
    {
        "run_briefing",
        "step_review",
        "approval",
        "pre_execution_approval",
        "route_approval",
        "provider_preflight",
        "verification_review",
        "deploy_assist",
        "start_approval",
        "human_checkpoint",
        "qualification_telegram_approval",
    }
)

_TERMINAL_STATUSES = frozenset(
    {
        "completed",
        "completed_noop",
        "failed",
        "cancelled",
        "canceled",
        "stopped",
    }
)


def parse_run_data(run_data: Any) -> dict[str, Any]:
    """Return run_data as a dict, accepting a JSON string or mapping."""
    if isinstance(run_data, dict):
        return run_data
    if isinstance(run_data, str) and run_data.strip():
        try:
            parsed = json.loads(run_data)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def checkpoint_gate_awaiting_approval(status: Any = "", run_data: Any = None) -> bool:
    """True when a live run is sitting at a checkpoint that still needs a human decision.

    ``last_checkpoint_gate`` alone is not enough: it survives a successful approval.
    The gate is still awaiting approval when ``waiting_kind`` is a checkpoint kind,
    or when the pending first/next step marker from the gate is still present.
    """
    current = str(status or "").strip().lower()
    if current in _TERMINAL_STATUSES:
        return False
    data = parse_run_data(run_data)
    kind = str(data.get("waiting_kind") or "").strip().lower()
    gate = str(data.get("last_checkpoint_gate") or "").strip().lower()
    if kind in CHECKPOINT_APPROVAL_KINDS:
        return True
    pending_marker = data.get("pending_first_step_id") or data.get("pending_next_step_id")
    if pending_marker and (gate in CHECKPOINT_APPROVAL_KINDS or kind in {"", gate}):
        return True
    if (
        gate in CHECKPOINT_APPROVAL_KINDS
        and data.get("approval_decision")
        and (data.get(f"{gate}_text") or data.get("waiting_prompt") or pending_marker)
        and kind in {"", gate}
        and current in {"running", "waiting", "queued", "initializing", ""}
        and pending_marker
    ):
        return True
    return False


def presented_checkpoint_status(status: Any, run_data: Any = None) -> str:
    """Report ``waiting`` for a gate-blocked run even if the row still says running."""
    current = str(status or "").strip().lower()
    if checkpoint_gate_awaiting_approval(current, run_data):
        return "waiting"
    return current


def restore_waiting_kind(run_data: dict[str, Any]) -> dict[str, Any]:
    """Fill waiting_kind from the open gate markers when a stale write dropped it."""
    data = dict(run_data or {})
    kind = str(data.get("waiting_kind") or "").strip().lower()
    if kind:
        return data
    gate = str(data.get("last_checkpoint_gate") or "").strip().lower()
    if data.get("pending_first_step_id") and gate in {"", "run_briefing"}:
        data["waiting_kind"] = "run_briefing"
    elif data.get("pending_next_step_id") and gate in {"", "step_review"}:
        data["waiting_kind"] = "step_review"
    elif gate in CHECKPOINT_APPROVAL_KINDS and (
        data.get("pending_first_step_id") or data.get("pending_next_step_id")
    ):
        data["waiting_kind"] = gate
    return data


def repair_run_checkpoint_waiting(run: Any, run_data: Any = None, *, ticket: Any = None) -> dict[str, Any]:
    """Persist ``waiting`` when a live run is still at an approval gate.

    Returns the (possibly restored) run_data dict. Safe to call on every status read.
    """
    data = restore_waiting_kind(parse_run_data(run_data if run_data is not None else getattr(run, "run_data", None)))
    status = str(getattr(run, "status", "") or "")
    if not checkpoint_gate_awaiting_approval(status, data):
        return data
    changed = False
    if str(getattr(run, "status", "") or "").strip().lower() != "waiting":
        run.status = "waiting"
        changed = True
    encoded = json.dumps(data)
    if getattr(run, "run_data", None) != encoded:
        run.run_data = encoded
        changed = True
    if ticket is not None:
        ticket_status = str(getattr(ticket, "workflow_status", "") or "").strip().lower()
        if ticket_status in {"", "queued", "running", "initializing"}:
            ticket.workflow_status = "waiting"
            changed = True
    if changed:
        # Caller owns the session commit.
        pass
    return data


def run_is_waiting_for_approval(run: Any, run_data: Any = None) -> bool:
    """True when continue / reissue / approval handlers should treat the run as waiting."""
    data = parse_run_data(run_data if run_data is not None else getattr(run, "run_data", None))
    status = str(getattr(run, "status", "") or "").strip().lower()
    if status == "waiting":
        return True
    return checkpoint_gate_awaiting_approval(status, data)

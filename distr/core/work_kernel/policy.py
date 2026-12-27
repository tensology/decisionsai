"""Single source of truth for work-item lanes, origins, run statuses, and closeout policy.

Every Kanban/Development/Trust gate MUST import these canonical sets instead of
re-declaring local copies, eliminating cross-module drift (e.g., lane aliases
missing from T2 state_guard or channel providers missing from G1 validation).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

QA_LANE_NAMES: frozenset[str] = frozenset({
    "qa",
    "qa / assess",
    "qa/assess",
    "review",
    "testing",
})

COMPLETE_LANE_NAMES: frozenset[str] = frozenset({
    "complete",
    "completed",
    "closed",
    "done",
    "shipped",
})

PROTECTED_FORWARD_LANES: frozenset[str] = QA_LANE_NAMES | COMPLETE_LANE_NAMES

# Incoming channel and proposal providers that do not launch via a board
# canonical contract unless they explicitly declare implementation flags.
# They are gated by T2 state_guard, typed closure_gate, and trust receipts.
INCOMING_CHANNEL_PROVIDERS: frozenset[str] = frozenset({
    "incoming_proposal",
    "mailshot",
    "gmail",
    "whatsapp",
    "telegram",
    "slack",
})

NON_COMPLETE_RUN_STATUSES: frozenset[str] = frozenset({
    "cancelled",
    "canceled",
    "failed",
    "interrupted",
    "queued",
    "running",
    "blocked",
    "round_limit",
    "stale",
    "wedged_tool",
    "run_cap",
    "timeout",
    "unverified",
    "waiting_on_billing",
    "none",
    "",
})


def normalize_lane(name: Any) -> str:
    """Normalize a Kanban lane name for canonical membership checks."""
    return " ".join(str(name or "").strip().lower().split())


def is_protected_forward_lane(lane: Any) -> bool:
    """Return True if moving to ``lane`` requires verified close-out."""
    return normalize_lane(lane) in PROTECTED_FORWARD_LANES


def is_incoming_channel_provider(provider: Any) -> bool:
    """Return True if ``provider`` is an incoming channel / proposal intake."""
    return str(provider or "").strip().lower() in INCOMING_CHANNEL_PROVIDERS


def ticket_field(ticket: Any, name: str, default: Any = None) -> Any:
    """Safely read an attribute or dict key from a ticket-like object."""
    if ticket is None:
        return default
    if isinstance(ticket, dict):
        return ticket.get(name, default)
    return getattr(ticket, name, default)


@dataclass(frozen=True)
class WorkEnvelope:
    """Normalized execution envelope for a ticket/thread close-out decision."""

    ticket_id: int | None
    target_lane: str
    source_provider: str = ""
    source_turn_id: str = ""
    has_canonical_packet: bool = False
    has_explicit_impl_contract: bool = False
    is_read_only: bool = False
    last_run_status: str | None = None
    read_only_violated: bool = False
    closure_gate_ok: bool = True


@dataclass(frozen=True)
class CloseoutDecision:
    """Deterministic close-out verdict returned by the unified policy kernel."""

    allowed: bool
    gate: str
    reason: str

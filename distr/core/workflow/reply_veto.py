"""Non-blocking veto countdown for medium-risk, proof-verified client replies.

When a run finishes with ``hindrance_score == 0`` on a medium-risk reply (e.g.
long reply or "it is live" claim on a normal ticket), instead of stalling
indefinitely behind manual approval, DecisionsAI schedules a short veto window
(default 15 seconds). the owner can cancel/hold it or flush it immediately; if
untouched, it delivers automatically once the countdown expires.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import threading
import uuid
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_VETO_SECONDS = 15

_lock = threading.Lock()
_pending: dict[str, dict[str, Any]] = {}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def schedule_reply_veto(
    *,
    ticket_id: int,
    channel: str,
    target: str,
    body: str,
    reason: str,
    deliver_fn: Callable[[], dict[str, Any]],
    veto_seconds: float = DEFAULT_VETO_SECONDS,
    completion_proof: dict[str, Any] | None = None,
    on_complete: Callable[[str, dict[str, Any]], None] | None = None,
    start_timer: bool = True,
) -> dict[str, Any]:
    """Schedule a cancellable countdown that runs ``deliver_fn`` when it expires."""
    seconds = max(0.0, float(veto_seconds))
    veto_id = f"veto-{uuid.uuid4().hex[:16]}"
    created_at = _utc_now()
    send_at = created_at + timedelta(seconds=seconds)

    entry: dict[str, Any] = {
        "veto_id": veto_id,
        "ticket_id": int(ticket_id),
        "channel": channel,
        "target": target,
        "body": body,
        "reason": reason,
        "veto_seconds": seconds,
        "created_at": created_at.isoformat(),
        "send_at": send_at.isoformat(),
        "status": "pending",
        "deliver_fn": deliver_fn,
        "on_complete": on_complete,
        "completion_proof": completion_proof,
        "timer": None,
        "outcome": None,
    }

    def _fire() -> None:
        flush_reply_veto(veto_id)

    with _lock:
        _pending[veto_id] = entry
        if start_timer and seconds > 0:
            timer = threading.Timer(seconds, _fire)
            timer.daemon = True
            entry["timer"] = timer
            timer.start()

    if start_timer and seconds == 0:
        return flush_reply_veto(veto_id)

    return _public_view(entry)


def cancel_reply_veto(veto_id: str, *, reason: str = "held by operator") -> dict[str, Any]:
    """Cancel a pending veto countdown before it sends."""
    with _lock:
        entry = _pending.get(veto_id)
        if entry is None:
            return {"veto_id": veto_id, "cancelled": False, "status": "not_found"}
        if entry["status"] != "pending":
            return {
                "veto_id": veto_id,
                "cancelled": entry["status"] == "cancelled",
                "status": entry["status"],
                "outcome": entry.get("outcome"),
            }
        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()
        entry["status"] = "cancelled"
        entry["cancel_reason"] = reason
        return {"veto_id": veto_id, "cancelled": True, "status": "cancelled", "reason": reason}


def flush_reply_veto(veto_id: str) -> dict[str, Any]:
    """Deliver a pending vetoed reply immediately (idempotent)."""
    with _lock:
        entry = _pending.get(veto_id)
        if entry is None:
            return {"veto_id": veto_id, "delivered": False, "status": "not_found"}
        if entry["status"] != "pending":
            outcome = entry.get("outcome")
            if isinstance(outcome, dict):
                return {**outcome, "veto_id": veto_id, "status": entry["status"]}
            return {"veto_id": veto_id, "delivered": False, "status": entry["status"]}
        timer = entry.get("timer")
        if timer is not None:
            timer.cancel()
        entry["status"] = "sending"
        deliver_fn = entry["deliver_fn"]
        on_complete = entry.get("on_complete")

    try:
        outcome = dict(deliver_fn() or {})
    except Exception as exc:
        logger.warning("Vetoed reply delivery failed for %s", veto_id, exc_info=True)
        outcome = {"delivered": False, "error": str(exc)}

    with _lock:
        entry["status"] = "sent" if outcome.get("delivered") else "failed"
        entry["outcome"] = outcome

    if callable(on_complete):
        try:
            on_complete(veto_id, outcome)
        except Exception:
            logger.debug("Veto completion callback failed for %s", veto_id, exc_info=True)

    return {**outcome, "veto_id": veto_id, "status": entry["status"]}


def get_reply_veto(veto_id: str) -> dict[str, Any] | None:
    """Inspect a veto entry without mutating it."""
    with _lock:
        entry = _pending.get(veto_id)
        return _public_view(entry) if entry is not None else None


def list_pending_reply_vetos() -> list[dict[str, Any]]:
    """Return all currently pending veto countdowns."""
    with _lock:
        return [_public_view(e) for e in _pending.values() if e["status"] == "pending"]


def clear_reply_vetos_for_tests() -> None:
    """Cancel and remove all tracked veto timers (test helper)."""
    with _lock:
        for entry in _pending.values():
            timer = entry.get("timer")
            if timer is not None:
                timer.cancel()
        _pending.clear()


def _public_view(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "delivered": False,
        "veto_pending": entry["status"] == "pending",
        "veto_id": entry["veto_id"],
        "veto_seconds": entry["veto_seconds"],
        "send_at": entry["send_at"],
        "status": entry["status"],
        "ticket_id": entry["ticket_id"],
        "channel": entry["channel"],
        "target": entry["target"],
        "body": entry["body"],
        "reason": entry["reason"],
        "policy_action": "veto_countdown",
        "completion_proof": entry.get("completion_proof"),
    }

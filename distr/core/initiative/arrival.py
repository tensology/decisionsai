"""Return-from-away ("arrival") check-in for Own outcomes.

Tracks when the operator was last active. When they return after an extended
absence (default 20 minutes) under ``own`` posture with ``Be my assistant``
enabled, surfaces at most ONE high-signal quiet thought from ``suggestion_store``
(e.g. a silent background research finding gathered while they were away) and
never interrupts during ``observe`` (Quiet) or ``operate`` (Standard).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

logger = logging.getLogger("distr.core.initiative.arrival")

DEFAULT_AWAY_THRESHOLD_S = 20 * 60.0   # 20 minutes away counts as an arrival
DEFAULT_ARRIVAL_COOLDOWN_S = 90 * 60.0  # at most one arrival greeting per 90 min
DEFAULT_THOUGHT_MAX_AGE_S = 8 * 3600.0  # only surface thoughts from last 8 hours
DEFAULT_POST_TURN_QUIET_S = 120.0       # never inject arrival nudges during/right after a turn
MIN_ARRIVAL_CONFIDENCE = 0.55

_LOCK = threading.Lock()
_LAST_ACTIVE_AT: float = 0.0
_LAST_ARRIVAL_AT: float = 0.0
_ACTIVE_TURN_COUNT: int = 0
_LAST_TURN_ENDED_AT: float = 0.0
_SPOKEN_IDS: set[int] = set()


def reset_state() -> None:
    """Reset in-memory arrival tracking (for tests)."""
    global _LAST_ACTIVE_AT, _LAST_ARRIVAL_AT, _ACTIVE_TURN_COUNT, _LAST_TURN_ENDED_AT
    with _LOCK:
        _LAST_ACTIVE_AT = 0.0
        _LAST_ARRIVAL_AT = 0.0
        _ACTIVE_TURN_COUNT = 0
        _LAST_TURN_ENDED_AT = 0.0
        _SPOKEN_IDS.clear()


def mark_turn_started(now: float | None = None) -> None:
    """Mark an interactive user turn active so arrival nudges never hijack the chat."""
    global _ACTIVE_TURN_COUNT, _LAST_ACTIVE_AT
    ts = float(now if now is not None else time.time())
    with _LOCK:
        _ACTIVE_TURN_COUNT += 1
        _LAST_ACTIVE_AT = ts


def mark_turn_finished(now: float | None = None) -> None:
    """Mark an interactive turn finished and start the post-turn quiet window."""
    global _ACTIVE_TURN_COUNT, _LAST_TURN_ENDED_AT, _LAST_ACTIVE_AT
    ts = float(now if now is not None else time.time())
    with _LOCK:
        _ACTIVE_TURN_COUNT = max(0, _ACTIVE_TURN_COUNT - 1)
        _LAST_TURN_ENDED_AT = ts
        _LAST_ACTIVE_AT = ts


def record_user_activity(now: float | None = None) -> float:
    """Record user presence and return the gap in seconds since prior activity."""
    global _LAST_ACTIVE_AT
    ts = float(now if now is not None else time.time())
    with _LOCK:
        prev = _LAST_ACTIVE_AT
        _LAST_ACTIVE_AT = ts
        return (ts - prev) if prev > 0.0 else 0.0


def maybe_run_arrival_checkin(
    settings: dict[str, Any],
    *,
    now: float | None = None,
    away_seconds: float | None = None,
    deliver_fn: Callable[[dict[str, Any], dict[str, Any]], str] | None = None,
) -> dict[str, Any] | None:
    """If the user just returned after being away, surface one top quiet thought.

    Only speaks under ``own`` posture when ``initiative_recommendations`` is on
    and outside quiet hours. Returns the surfaced item or None.
    """
    global _LAST_ARRIVAL_AT

    if not bool(settings.get("initiative_recommendations")):
        return None

    from distr.core.initiative.policy import migrate_initiative_level

    level = migrate_initiative_level(str(settings.get("initiative_level") or "operate"))
    if level != "own":
        return None

    try:
        from distr.core.initiative.value_monitor import _is_quiet_hours

        if _is_quiet_hours(settings):
            return None
    except Exception:
        pass

    ts = float(now if now is not None else time.time())
    try:
        away_min_s = max(
            60.0,
            float(settings.get("initiative_arrival_away_seconds", DEFAULT_AWAY_THRESHOLD_S)),
        )
    except (TypeError, ValueError):
        away_min_s = DEFAULT_AWAY_THRESHOLD_S

    gap = float(away_seconds) if away_seconds is not None else record_user_activity(ts)
    if gap < away_min_s:
        return None

    with _LOCK:
        if _ACTIVE_TURN_COUNT > 0:
            return None
        if _LAST_TURN_ENDED_AT > 0.0 and (ts - _LAST_TURN_ENDED_AT) < DEFAULT_POST_TURN_QUIET_S:
            return None
        if _LAST_ARRIVAL_AT > 0.0 and (ts - _LAST_ARRIVAL_AT) < DEFAULT_ARRIVAL_COOLDOWN_S:
            return None

    from distr.core.initiative import suggestion_store as store

    candidates = store.recent(limit=15, include_dismissed=False)
    cutoff = ts - DEFAULT_THOUGHT_MAX_AGE_S
    best: dict[str, Any] | None = None
    best_score = -1.0
    for item in candidates:
        item_id = int(item.get("id") or 0)
        if item_id in _SPOKEN_IDS:
            continue
        created_at = float(item.get("created_at") or 0.0)
        if created_at < cutoff:
            continue
        conf = float(item.get("confidence") or 0.0)
        if conf < MIN_ARRIVAL_CONFIDENCE:
            continue
        # Slightly prefer fresh silent research findings on arrival.
        rank = conf + (0.08 if item.get("kind") == "research-lead" else 0.0)
        if rank > best_score:
            best_score = rank
            best = item

    if best is None:
        return None

    with _LOCK:
        _LAST_ARRIVAL_AT = ts
        if best.get("id"):
            _SPOKEN_IDS.add(int(best["id"]))

    if deliver_fn is not None:
        deliver_fn(best, settings)
    else:
        from distr.core.initiative.service.helpers import _deliver_suggestion

        _deliver_suggestion(best, settings, interrupt=True)

    logger.info(
        "Initiative arrival check-in surfaced thought id=%s kind=%s after %.0fs away",
        best.get("id"),
        best.get("kind"),
        gap,
    )
    return best

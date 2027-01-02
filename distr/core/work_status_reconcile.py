"""Shared liveness and age helpers for in-flight work summaries.

A row marked running/in_progress/waiting is live only when a process, a recent
heartbeat or step activity, or the agent job queue proves it. Stale rows stay
out of the running count.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any

DEFAULT_LIVE_WINDOW_SECONDS = 30 * 60
DEFAULT_FAILURE_WINDOW_SECONDS = 24 * 60 * 60

_RUNNING = frozenset({"running", "in_progress", "executing", "initializing"})
_WAITING = frozenset({"waiting", "paused"})
_QUEUED = frozenset({"queued", "pending"})
_FAILED = frozenset({"failed", "error", "execution_failed"})


def live_window_seconds() -> int:
    raw = os.environ.get("DECISIONS_STATUS_LIVE_WINDOW_SECONDS", "").strip()
    try:
        return max(60, int(raw)) if raw else DEFAULT_LIVE_WINDOW_SECONDS
    except ValueError:
        return DEFAULT_LIVE_WINDOW_SECONDS


def failure_window_seconds() -> int:
    raw = os.environ.get("DECISIONS_STATUS_FAILURE_WINDOW_SECONDS", "").strip()
    try:
        return max(60, int(raw)) if raw else DEFAULT_FAILURE_WINDOW_SECONDS
    except ValueError:
        return DEFAULT_FAILURE_WINDOW_SECONDS


def as_epoch(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1000.0 if number > 1e12 else number
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamp.timestamp()
    text_value = str(value).strip()
    if not text_value:
        return None
    try:
        return float(text_value)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text_value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except ValueError:
        return None


def format_age(value: Any, *, now: float | None = None) -> str:
    """Human age such as '3d ago'. Always returns a non-empty label."""
    epoch = as_epoch(value)
    current = float(now if now is not None else time.time())
    if epoch is None:
        return "age unknown"
    seconds = max(0, int(current - epoch))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def pid_is_alive(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def latest_activity_epoch(item: dict[str, Any] | None) -> float | None:
    row = item or {}
    stamps = [
        as_epoch(row.get(key))
        for key in (
            "heartbeat_at",
            "last_activity_at",
            "step_activity_at",
            "session_updated_at",
            "last_seen_at",
            "modified_date",
            "updated_at",
            "started_at",
            "created_at",
            "created_date",
        )
    ]
    present = [stamp for stamp in stamps if stamp is not None]
    return max(present) if present else None


RUNNING_VIEW_STATUSES = frozenset({
    "running", "in_progress", "executing", "initializing", "queued", "busy", "starting",
})


def is_provably_alive(
    item: dict[str, Any] | None,
    *,
    now: float | None = None,
    window_seconds: int | None = None,
) -> bool:
    """True when a pid, recent activity, or the job queue proves the item is live."""
    row = item or {}
    if pid_is_alive(row.get("pid")):
        return True
    if bool(row.get("job_queue_live")) or bool(row.get("active_turn")) or bool(row.get("process_live")):
        return True
    current = float(now if now is not None else time.time())
    window = int(window_seconds if window_seconds is not None else live_window_seconds())
    activity = latest_activity_epoch(row)
    return activity is not None and (current - activity) <= window


def owner_is_live(
    item: dict[str, Any] | None,
    *,
    now: float | None = None,
    window_seconds: int | None = None,
) -> bool:
    """A Development thread or turn is running only with a live owner."""
    return is_provably_alive(item, now=now, window_seconds=window_seconds)


def present_thread_execution(
    execution: dict[str, Any] | None,
    owner: dict[str, Any] | None = None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Show running only when the owner is live; otherwise interrupted with age."""
    row = dict(execution or {})
    status = _norm(row.get("status"))
    if status not in RUNNING_VIEW_STATUSES:
        return row
    proof = dict(owner or {})
    for key in (
        "pid", "job_queue_live", "active_turn", "process_live",
        "heartbeat_at", "last_activity_at", "step_activity_at",
        "session_updated_at", "last_seen_at", "modified_date",
        "updated_at", "started_at", "created_at", "created_date",
    ):
        if key not in proof and key in row:
            proof[key] = row.get(key)
    current = float(now if now is not None else time.time())
    if owner_is_live(proof, now=current):
        return row
    activity = latest_activity_epoch(proof) or latest_activity_epoch(row)
    age = format_age(activity or row.get("started_at"), now=current)
    row["status"] = "interrupted"
    row["interrupted"] = True
    row["age"] = age
    row["activity_status"] = "interrupted"
    if not row.get("summary"):
        row["summary"] = f"interrupted ({age})"
    return row


def _norm(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


def classify_progress_item(
    item: dict[str, Any] | None,
    *,
    now: float | None = None,
    live_window: int | None = None,
    failure_window: int | None = None,
    include_older_failures: bool = False,
) -> dict[str, Any]:
    """Classify one workflow, run, or job for the in-flight summary."""
    row = dict(item or {})
    current = float(now if now is not None else time.time())
    live_window = int(live_window if live_window is not None else live_window_seconds())
    failure_window = int(failure_window if failure_window is not None else failure_window_seconds())
    status = _norm(row.get("status"))
    created = row.get("created_at") or row.get("created_date") or row.get("started_at")
    activity = latest_activity_epoch(row)
    age = format_age(created or activity, now=current)
    last_activity = format_age(activity, now=current)
    label = str(row.get("label") or row.get("name") or row.get("title") or "item")
    alive = is_provably_alive(row, now=current, window_seconds=live_window)

    bucket = "hidden"
    if status in _RUNNING:
        bucket = "running" if alive else "stale"
    elif status in _WAITING:
        bucket = "waiting" if alive else "stale"
    elif status in _QUEUED:
        bucket = "queued"
    elif status in _FAILED:
        failed_at = as_epoch(row.get("completed_at") or activity or created)
        recent = failed_at is not None and (current - failed_at) <= failure_window
        bucket = "failed" if recent or include_older_failures else "older_failed"

    line = f"{label} [{status or 'unknown'}] (age {age}, last activity {last_activity})"
    if bucket == "stale":
        line = f"{label} [stale, no activity for {last_activity}] (age {age}, last activity {last_activity})"
    return {
        "bucket": bucket,
        "status": status,
        "label": label,
        "age": age,
        "last_activity": last_activity,
        "alive": alive,
        "line": line,
        "include": bucket in {"running", "waiting", "queued", "failed"},
    }


def summarize_progress_items(
    items: list[dict[str, Any]],
    *,
    now: float | None = None,
    include_older_failures: bool = False,
    include_stale: bool = False,
) -> dict[str, Any]:
    """Bucket classified items and build the spoken/reference summary counts."""
    current = float(now if now is not None else time.time())
    buckets: dict[str, list[dict[str, Any]]] = {
        "running": [],
        "waiting": [],
        "queued": [],
        "failed": [],
        "stale": [],
        "older_failed": [],
    }
    for item in items:
        classified = classify_progress_item(
            item,
            now=current,
            include_older_failures=include_older_failures,
        )
        buckets.setdefault(classified["bucket"], []).append(classified)
    if include_stale:
        visible_stale = buckets["stale"]
    else:
        visible_stale = []
    if include_older_failures:
        buckets["failed"].extend(buckets["older_failed"])
        buckets["older_failed"] = []
    return {
        "running": buckets["running"],
        "waiting": buckets["waiting"],
        "queued": buckets["queued"],
        "failed": buckets["failed"],
        "stale": buckets["stale"],
        "visible_stale": visible_stale,
        "older_failed": buckets["older_failed"],
        "counts": {
            "running": len(buckets["running"]),
            "waiting": len(buckets["waiting"]),
            "queued": len(buckets["queued"]),
            "failed": len(buckets["failed"]),
            "stale": len(buckets["stale"]),
            "older_failed": len(buckets["older_failed"]),
        },
    }

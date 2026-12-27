"""Persisted live step checklists for Development threads.

Shared across native turns (via the ``update_steps`` project tool), CLI
harnesses (Codex ``update_plan`` / ``todo_list``, Claude ``TodoWrite``, Pi
``update_steps``), and the Development web API so every multi-step task drives
the exact same inline Antigravity-style checklist in real time.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

logger = logging.getLogger("distr.core.turn_runtime.thread_steps")

ALLOWED_STEP_STATUSES = frozenset({"pending", "in_progress", "done", "skipped", "failed"})

_STATUS_ALIASES = {
    "pending": "pending",
    "todo": "pending",
    "to_do": "pending",
    "not_started": "pending",
    "queued": "pending",
    "open": "pending",
    "in_progress": "in_progress",
    "in-progress": "in_progress",
    "inprogress": "in_progress",
    "running": "in_progress",
    "active": "in_progress",
    "working": "in_progress",
    "started": "in_progress",
    "done": "done",
    "completed": "done",
    "complete": "done",
    "finished": "done",
    "passed": "done",
    "success": "done",
    "skipped": "skipped",
    "skip": "skipped",
    "cancelled": "skipped",
    "canceled": "skipped",
    "failed": "failed",
    "fail": "failed",
    "error": "failed",
    "blocked": "failed",
}

_STEP_TOOL_NAMES = frozenset(
    {
        "update_steps",
        "todowrite",
        "todo_write",
        "write_todos",
        "update_plan",
        "set_plan",
        "plan_steps",
        "task_plan",
    }
)


def normalize_step_status(value: Any) -> str:
    raw = str(value or "pending").strip().lower().replace(" ", "_")
    return _STATUS_ALIASES.get(raw, "pending")


def normalize_thread_steps(raw_steps: Any, *, limit: int = 25) -> list[dict[str, str]]:
    """Validate and normalize a list of step dicts into [{id, title, status}]."""
    if not isinstance(raw_steps, list):
        return []
    cleaned: list[dict[str, str]] = []
    for idx, item in enumerate(raw_steps[:limit]):
        if isinstance(item, str):
            title = item.strip()[:200]
            if not title:
                continue
            cleaned.append({"id": f"step-{idx + 1}", "title": title, "status": "pending"})
            continue
        if not isinstance(item, dict):
            continue
        title = str(
            item.get("title")
            or item.get("step")
            or item.get("content")
            or item.get("text")
            or item.get("label")
            or item.get("name")
            or ""
        ).strip()[:200]
        if not title:
            continue
        status = normalize_step_status(item.get("status") or ("done" if item.get("completed") is True else "pending"))
        step_id = str(item.get("id") or f"step-{idx + 1}").strip()[:64] or f"step-{idx + 1}"
        cleaned.append({"id": step_id, "title": title, "status": status})
    return cleaned


def _broadcast_thread_steps(
    chat_id: int,
    steps: list[dict[str, str]],
    *,
    focus: str = "",
    started_at: str | None = None,
) -> None:
    try:
        from distr.gui.web.routes.chat import publish_chat_event_threadsafe

        publish_chat_event_threadsafe(
            {
                "event": "thread_steps",
                "chat_id": int(chat_id),
                "steps": steps,
                "focus": focus,
                "started_at": started_at,
            }
        )
    except Exception:
        logger.debug("Could not broadcast thread_steps for chat %s", chat_id, exc_info=True)


def extract_thread_steps_state(raw_params: Any) -> dict[str, Any]:
    """Extract normalized steps, focus, and started_at from chat/thread params.

    Reads surface-neutral ``params["thread_steps"]`` first, falling back to
    ``params["development"]`` for legacy Development threads.
    """
    if isinstance(raw_params, str):
        try:
            params = json.loads(raw_params or "{}")
        except (TypeError, ValueError, json.JSONDecodeError):
            params = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        params = {}
    if not isinstance(params, dict):
        params = {}

    ts = params.get("thread_steps") if isinstance(params.get("thread_steps"), dict) else None
    dev = params.get("development") if isinstance(params.get("development"), dict) else {}
    if ts is not None:
        raw_steps = ts.get("steps")
        focus = str(ts.get("focus") or "").strip()[:200]
        started_at = ts.get("started_at") or None
        updated_at = ts.get("updated_at") or None
    else:
        raw_steps = dev.get("steps")
        focus = str(dev.get("steps_focus") or "").strip()[:200]
        started_at = dev.get("steps_started_at") or None
        updated_at = dev.get("steps_updated_at") or None
    return {
        "steps": normalize_thread_steps(raw_steps),
        "focus": focus,
        "started_at": started_at,
        "updated_at": updated_at,
    }


def load_thread_steps_state(chat_id: int) -> dict[str, Any]:
    """Load persisted steps, focus text, and start timestamp for a chat or thread."""
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        if chat is None:
            raise LookupError("Thread not found.")
        return extract_thread_steps_state(chat.params)


def load_thread_steps(chat_id: int) -> list[dict[str, str]]:
    """Load persisted steps for a Development thread."""
    return load_thread_steps_state(chat_id)["steps"]


def save_thread_steps(
    chat_id: int,
    raw_steps: Any,
    *,
    focus: str | None = None,
    broadcast: bool = True,
) -> list[dict[str, str]]:
    """Persist normalized steps on a chat or Development thread and optionally broadcast over WS."""
    from distr.core.db import Chat, get_session
    from distr.core.workflow.development_threads import is_development_thread

    cleaned = normalize_thread_steps(raw_steps)
    has_active = any(step["status"] == "in_progress" for step in cleaned)
    with get_session() as db:
        chat = db.get(Chat, int(chat_id))
        if chat is None:
            raise LookupError("Thread not found.")
        owned_by_development = is_development_thread(db, chat)
        params = json.loads(chat.params or "{}") if isinstance(chat.params, str) else dict(chat.params or {})
        if not isinstance(params, dict):
            params = {}
        prior = extract_thread_steps_state(params)
        if focus is not None:
            focus_text = str(focus).strip()[:200]
        elif has_active:
            active_step = next((s for s in cleaned if s["status"] == "in_progress"), None)
            focus_text = str(prior.get("focus") or (active_step["title"] if active_step else "")).strip()[:200]
        else:
            focus_text = ""
        if has_active:
            started_at = prior.get("started_at") or datetime.now(timezone.utc).isoformat()
        else:
            started_at = None

        now_iso = datetime.now(timezone.utc).isoformat()
        params["thread_steps"] = {
            "steps": cleaned,
            "focus": focus_text,
            "started_at": started_at,
            "updated_at": now_iso if cleaned else None,
        }
        if owned_by_development:
            dev = params.get("development")
            if not isinstance(dev, dict):
                dev = {}
            dev["steps"] = cleaned
            dev["steps_focus"] = focus_text
            if started_at:
                dev["steps_started_at"] = started_at
            else:
                dev.pop("steps_started_at", None)
            if cleaned:
                dev["steps_updated_at"] = now_iso
            else:
                dev.pop("steps_updated_at", None)
            params["development"] = dev
        chat.params = json.dumps(params, ensure_ascii=False, default=str)
        db.commit()
    if broadcast:
        _broadcast_thread_steps(int(chat_id), cleaned, focus=focus_text, started_at=started_at)
    return cleaned


def clear_stale_thread_steps(chat_id: int, *, broadcast: bool = True) -> bool:
    """Clear persisted steps from an earlier turn when a new turn starts.

    Preserves checklists that still have an ``in_progress`` step (such as a
    running background workstream fanout) while clearing completed, failed, or
    abandoned checklists so they never re-appear under unrelated new messages.
    """
    try:
        steps = load_thread_steps(int(chat_id))
    except Exception:
        return False
    if not steps:
        return False
    if any(step.get("status") == "in_progress" for step in steps):
        return False
    try:
        save_thread_steps(int(chat_id), [], focus="", broadcast=broadcast)
        return True
    except Exception:
        logger.debug("Could not clear stale thread steps for chat %s", chat_id, exc_info=True)
        return False


def finalize_thread_steps(chat_id: int, *, status: str) -> list[dict[str, str]]:
    """Reconcile any leftover in_progress steps when a Development turn terminates.

    Prevents the UI loader from spinning forever if the agent finished or failed
    without emitting a final ``update_steps`` call.
    """
    try:
        steps = load_thread_steps(int(chat_id))
    except Exception:
        return []
    if not steps:
        return []
    normalized_run = str(status or "").strip().lower()
    changed = False
    updated: list[dict[str, str]] = []
    if normalized_run in {"failed", "error", "cancelled", "canceled", "blocked"}:
        for step in steps:
            if step["status"] == "in_progress":
                updated.append({**step, "status": "failed"})
                changed = True
            else:
                updated.append(step)
    elif normalized_run == "completed":
        # If the run completed cleanly and only active steps remain with no pending
        # steps left after them, mark them done so the checklist matches reality.
        has_pending = any(step["status"] == "pending" for step in steps)
        for step in steps:
            if step["status"] == "in_progress" and not has_pending:
                updated.append({**step, "status": "done"})
                changed = True
            else:
                updated.append(step)
    else:
        return steps
    if not changed:
        return steps
    try:
        return save_thread_steps(int(chat_id), updated, broadcast=True)
    except Exception:
        logger.debug("Could not finalize thread steps for chat %s", chat_id, exc_info=True)
        return steps


def _parse_json_maybe(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return json.loads(text)
            except (TypeError, ValueError, json.JSONDecodeError):
                return None
    return value


def extract_steps_from_tool_call(
    tool_name: str,
    arguments: Any = None,
    result: Any = None,
    *,
    item: dict[str, Any] | None = None,
) -> list[dict[str, str]] | None:
    """Extract normalized steps from native or CLI harness plan/todo tool events."""
    clean_tool = str(tool_name or "").strip().lower()
    item_type = str((item or {}).get("type") or "").strip().lower()

    # Handle structured CLI plan / todo_list items directly (e.g. Codex todo_list)
    if item and item_type in {"todo_list", "plan", "plan_update", "steps"}:
        for key in ("items", "steps", "todos", "plan"):
            candidate = item.get(key)
            if isinstance(candidate, list):
                normalized = normalize_thread_steps(candidate)
                if normalized:
                    return normalized

    is_step_tool = clean_tool in _STEP_TOOL_NAMES or any(
        clean_tool.endswith(f".{name}") or clean_tool.endswith(f"_{name}")
        for name in ("update_steps", "todowrite", "todo_write", "update_plan", "write_todos")
    )
    if not is_step_tool:
        return None

    for source in (arguments, result, item):
        parsed = _parse_json_maybe(source)
        if isinstance(parsed, list):
            normalized = normalize_thread_steps(parsed)
            if normalized:
                return normalized
        if isinstance(parsed, dict):
            for key in ("steps", "todos", "plan", "items"):
                candidate = parsed.get(key)
                if isinstance(candidate, list):
                    normalized = normalize_thread_steps(candidate)
                    if normalized:
                        return normalized
            # Nested output/result envelope
            nested = parsed.get("output") or parsed.get("result")
            if isinstance(nested, dict):
                for key in ("steps", "todos", "plan", "items"):
                    candidate = nested.get(key)
                    if isinstance(candidate, list):
                        normalized = normalize_thread_steps(candidate)
                        if normalized:
                            return normalized
    return None

"""Owned scheduled-automation control commands for Development turns."""
from __future__ import annotations

from datetime import datetime, timedelta
import json
import re
from typing import Any

from distr.core.chat import _chat_params
from distr.core.db import Chat
from distr.core.db.time import utc_now_naive

from ._runtime import dh as _dh


def _owned_automation_schedule_from_prompt(prompt: str, current: dict[str, Any]) -> dict[str, Any] | None:
    text = str(prompt or "").strip().lower()
    prefix = re.match(
        r"^(?:please\s+)?(?:(?:change|set|make)\s+"
        r"(?:(?:the|this|its)\s+)?(?:schedule|run time|it)\s+(?:to|for)\s+"
        r"|(?:run|schedule)\s+(?:it\s+)?(?=(?:every|once|hourly|daily|weekly|monthly|weekday|weekdays|at|on)\b))",
        text,
    )
    if not prefix:
        return None
    lowered = text[prefix.end():].rstrip(".!")
    if re.search(r"[\n.!?;]", lowered):
        return None
    time_value = str(current.get("time") or "09:00")
    match = re.search(r"(?:\bat\s+|^)(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", lowered)
    if match:
        hour = int(match.group(1))
        minute = int(match.group(2) or 0)
        suffix = str(match.group(3) or "")
        if suffix == "pm" and hour < 12:
            hour += 12
        elif suffix == "am" and hour == 12:
            hour = 0
        if hour > 23 or minute > 59:
            raise ValueError("Invalid schedule time.")
        time_value = f"{hour:02d}:{minute:02d}"
    timezone_name = str(current.get("timezone") or "")
    interval = re.search(r"\bevery\s+(\d+)\s*(seconds?|secs?|minutes?|mins?|hours?|hrs?)\b", lowered)
    if interval:
        value = int(interval.group(1))
        unit = interval.group(2)
        if unit.startswith(("hour", "hr")):
            value *= 60
            unit = "minutes"
        else:
            unit = "seconds" if unit.startswith("sec") else "minutes"
        return {"kind": "interval", "interval": value, "interval_unit": unit, "timezone": timezone_name}
    one_time_day = re.search(r"\b(today|tomorrow)\b", lowered)
    explicit_date = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b", lowered)
    if "once" in lowered or one_time_day or explicit_date:
        if explicit_date:
            run_date = datetime.strptime(explicit_date.group(1), "%Y-%m-%d").date()
        elif one_time_day:
            run_date = (datetime.now() + timedelta(days=1 if one_time_day.group(1) == "tomorrow" else 0)).date()
        else:
            current_run_at = str(current.get("run_at") or "")
            run_date = datetime.fromisoformat(current_run_at.replace("Z", "+00:00")).date() if current_run_at else datetime.now().date()
        return {"kind": "once", "run_at": f"{run_date.isoformat()}T{time_value}", "timezone": timezone_name}
    if "weekday" in lowered or "monday to friday" in lowered:
        return {"kind": "weekly", "time": time_value, "days": "1,2,3,4,5", "timezone": timezone_name}
    day_map = {
        "monday": "1", "tuesday": "2", "wednesday": "3", "thursday": "4",
        "friday": "5", "saturday": "6", "sunday": "0",
    }
    named_day = next((number for name, number in day_map.items() if name in lowered), None)
    if named_day:
        return {"kind": "weekly", "time": time_value, "days": named_day, "timezone": timezone_name}
    if "hourly" in lowered or "every hour" in lowered:
        return {"kind": "hourly", "timezone": timezone_name}
    if "monthly" in lowered or "every month" in lowered:
        month_day = re.search(r"\b(?:day|on the)\s+(\d{1,2})(?:st|nd|rd|th)?\b", lowered)
        days = month_day.group(1) if month_day else str(current.get("days") or "1")
        return {"kind": "monthly", "time": time_value, "days": days, "timezone": timezone_name}
    if "daily" in lowered or "every day" in lowered:
        return {"kind": "daily", "time": time_value, "timezone": timezone_name}
    if match:
        kind = str(current.get("kind") or "daily")
        if kind == "once":
            current_run_at = str(current.get("run_at") or "")
            run_date = current_run_at.split("T", 1)[0] if "T" in current_run_at else datetime.now().date().isoformat()
            return {**current, "kind": "once", "run_at": f"{run_date}T{time_value}", "timezone": timezone_name}
        return {**current, "kind": kind, "time": time_value, "timezone": timezone_name}
    return None


def _handle_owned_automation_control(
    chat_id: int,
    prompt: str,
    metadata: dict[str, Any],
    *,
    assessment: dict[str, Any],
) -> dict[str, Any] | None:
    if assessment.get("source") == "automation_import_configuration":
        return None
    if str(metadata.get("source_type") or "").lower() != "automation":
        return None
    automation_id = str(metadata.get("source_ref") or "").strip()
    if not automation_id:
        return None
    from distr.core.automation.store import delete_automation, get_automation, update_automation
    from distr.core.chat_turns import complete_turn, latest_active_turn_id

    automation = get_automation(automation_id)
    if not automation:
        return None
    lowered = str(prompt or "").strip().lower()
    current_turn_id = int(latest_active_turn_id(chat_id) or 0)

    def reply(message: str) -> dict[str, str]:
        _dh()._write_response(chat_id, current_turn_id or None, message)
        if current_turn_id:
            complete_turn(chat_id, turn_id=current_turn_id, display_text=message)
        return {"message": message}

    with _dh().get_session() as db:
        root = db.get(Chat, int(chat_id))
        params = _chat_params(root.params) if root is not None else {}
        pending = params.get("automation_delete_confirmation")
    pending = pending if isinstance(pending, dict) else {}
    try:
        pending_expires_at = datetime.fromisoformat(str(pending.get("expires_at") or ""))
    except ValueError:
        pending_expires_at = None
    pending_valid = bool(
        pending.get("automation_id") == automation_id
        and pending_expires_at is not None
        and pending_expires_at > utc_now_naive()
    )

    def clear_pending_confirmation() -> None:
        with _dh().get_session() as db:
            selected = db.get(Chat, int(chat_id))
            if selected is None:
                return
            selected_params = _chat_params(selected.params)
            selected_params.pop("automation_delete_confirmation", None)
            selected.params = json.dumps(selected_params, ensure_ascii=False, default=str)
            db.commit()

    if pending and not pending_valid:
        clear_pending_confirmation()
        pending = {}
    confirms_pending = bool(
        pending_valid
        and current_turn_id > int(pending.get("requested_turn_id") or 0)
        and (
            re.fullmatch(r"(?:yes|confirm(?:ed)?)(?:[, ]+(?:delete|remove)(?:\s+(?:it|(?:this|the) (?:automation|schedule|scheduled task)))?)?[.!]?", lowered)
        )
    )
    if confirms_pending:
        deleted = delete_automation(automation_id)
        return {
            "status": "completed" if deleted else "failed",
            "direct": True,
            "execution_mode": "automation_control",
            "automation_control": "delete",
            "automation_id": automation_id,
            "deleted": deleted,
        }
    if pending_valid and current_turn_id > int(pending.get("requested_turn_id") or 0):
        rejected = bool(
            lowered in {"no", "cancel", "do not delete", "don't delete", "keep it"}
            or re.search(r"\b(no|cancel|keep)\b.*\b(delete|remove|schedule|automation|it)\b", lowered)
        )
        clear_pending_confirmation()
        if rejected:
            return {
                "status": "completed",
                "direct": True,
                "execution_mode": "automation_control",
                "automation_control": "delete_cancelled",
                "automation_id": automation_id,
                **reply("Deletion cancelled. The scheduled task is still available."),
            }
    control = re.fullmatch(
        r"(?:please\s+)?(delete|remove|pause|resume|unpause)\s+"
        r"(?:(?:this|the|my)\s+)?(?:schedule|automation|scheduled task)[.!]?",
        lowered,
    )
    action = control.group(1) if control else ""
    if action in {"delete", "remove"}:
        with _dh().get_session() as db:
            root = db.get(Chat, int(chat_id))
            if root is None:
                raise LookupError("Automation thread not found.")
            params = _chat_params(root.params)
            params["automation_delete_confirmation"] = {
                "automation_id": automation_id,
                "requested_turn_id": current_turn_id,
                "expires_at": (utc_now_naive() + timedelta(minutes=5)).isoformat(),
            }
            root.params = json.dumps(params, ensure_ascii=False, default=str)
            db.commit()
        message = "Please confirm in a new message that you want to delete this scheduled task and its thread."
        return {
            "status": "waiting",
            "direct": True,
            "execution_mode": "automation_control",
            "automation_control": "delete_confirmation",
            "automation_id": automation_id,
            **reply(message),
        }
    if action == "pause":
        updated = update_automation(automation_id, status="paused")
        return {"status": "completed", "direct": True, "execution_mode": "automation_control",
                "automation": updated, **reply("This scheduled task is paused.")}
    if action in {"resume", "unpause"}:
        updated = update_automation(automation_id, status="active")
        return {"status": "completed", "direct": True, "execution_mode": "automation_control",
                "automation": updated, **reply("This scheduled task is active again.")}
    if re.fullmatch(r"(?:please\s+)?run\s+(?:(?:it|this\s+(?:schedule|automation|task))\s+)?now[.!]?", lowered):
        from distr.core.automation_orchestrator import dispatch_automation_to_current_chat

        return dispatch_automation_to_current_chat(automation, manual=True)
    schedule = _owned_automation_schedule_from_prompt(prompt, automation.get("schedule") or {})
    if schedule is not None:
        updated = update_automation(automation_id, schedule=schedule)
        return {"status": "completed", "direct": True, "execution_mode": "automation_control",
                "automation": updated, **reply("The schedule has been updated.")}
    return None

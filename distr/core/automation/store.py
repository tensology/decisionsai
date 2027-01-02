"""Automation persistence — first-class rows, not disguised workflows."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from distr.core.db import get_session
from distr.core.db.automation import Automation, AutomationRun
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep

logger = logging.getLogger(__name__)

AUTOMATION_SURFACE = "automation"
LEGACY_ID_PREFIX = "wf_"
PUBLIC_ID_PREFIX = "auto_"


class AutomationStoreError(ValueError):
    """Domain validation error for automation CRUD."""


def utc_now() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def json_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        loaded = json.loads(str(raw))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def public_id(record_id: int) -> str:
    return f"{PUBLIC_ID_PREFIX}{int(record_id)}"


def legacy_public_id(workflow_id: int) -> str:
    return f"{LEGACY_ID_PREFIX}{int(workflow_id)}"


def parse_public_id(raw: str | int) -> tuple[str, int]:
    """Return (kind, id) where kind is 'auto' or 'wf' (legacy workflow id)."""
    text = str(raw or "").strip()
    if text.startswith(PUBLIC_ID_PREFIX):
        suffix = text[len(PUBLIC_ID_PREFIX) :]
        if suffix.isdigit():
            return "auto", int(suffix)
    if text.startswith(LEGACY_ID_PREFIX):
        suffix = text[len(LEGACY_ID_PREFIX) :]
        if suffix.isdigit():
            return "wf", int(suffix)
    if text.isdigit():
        return "auto", int(text)
    raise AutomationStoreError("Automation not found")


def notify_automation_data_changed() -> None:
    try:
        from distr.gui.web.workflow_events import increment_workflow_updated

        increment_workflow_updated()
    except Exception:
        pass


def iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def normalize_schedule(schedule: dict[str, Any] | None, *, strict: bool = False) -> dict[str, Any]:
    from distr.core.workflow.scheduler import normalize_schedule_time

    schedule = schedule if isinstance(schedule, dict) else {}
    kind = str(schedule.get("kind") or schedule.get("frequency") or "daily").strip().lower()
    if kind in {"15m", "15min"}:
        kind = "interval"
        schedule = {
            **schedule,
            "kind": "interval",
            "interval": schedule.get("interval") or 15,
            "interval_unit": schedule.get("interval_unit") or "minutes",
        }
    if kind in {"30m", "30min"}:
        kind = "interval"
        schedule = {
            **schedule,
            "kind": "interval",
            "interval": schedule.get("interval") or 30,
            "interval_unit": schedule.get("interval_unit") or "minutes",
        }
    if kind == "weekdays":
        kind = "weekly"
        schedule = {**schedule, "kind": "weekly", "days": "1,2,3,4,5"}
    if kind not in {"once", "interval", "15min", "30min", "hourly", "daily", "weekly", "monthly", "yearly", "cron"}:
        if strict:
            raise AutomationStoreError(f"Unsupported schedule kind: {kind or 'empty'}")
        kind = "daily"
    time_value = str(schedule.get("time") or "09:00")
    if strict and kind in {"daily", "weekly", "monthly", "yearly"} and "," not in str(schedule.get("time") or ""):
        # (comma-separated multi-time lists keep the legacy normalizer below)
        # autocog: strict calendar validation (time, weekdays, day of month, month).
        from distr.core.automation.schedule_cron import ScheduleValidationError, validate_calendar_schedule

        try:
            candidate = {**schedule, "kind": kind, "time": normalize_schedule_time(str(schedule.get("time") or "09:00"))}
            if candidate.get("days") is None:
                candidate["days"] = "1"
            checked = validate_calendar_schedule(candidate)
        except (ScheduleValidationError, ValueError) as exc:
            raise AutomationStoreError(str(exc)) from exc
        schedule = {**schedule, **checked}
    if kind in {"daily", "weekly", "monthly", "yearly"}:
        try:
            time_value = normalize_schedule_time(time_value, default="09:00")
        except ValueError as exc:
            if strict:
                raise AutomationStoreError(str(exc)) from exc
            time_value = "09:00"
    cron_expr = ""
    if kind == "cron":
        # gap1 2026-10-29: raw 5-field cron evaluated in the schedule's timezone
        # (e.g. "1-51/10 7-19 * * *" + Africa/Johannesburg = every 10 min 07:01-19:51).
        from distr.core.automation.schedule_cron import validate_cron_expression

        try:
            cron_expr = validate_cron_expression(schedule.get("cron") or schedule.get("expression") or "", schedule.get("timezone"))
        except ValueError as exc:
            if strict:
                raise AutomationStoreError(str(exc)) from exc
            cron_expr = ""
    run_at = str(schedule.get("run_at") or "").strip()
    if kind == "once" and strict:
        if not run_at:
            raise AutomationStoreError("Run-at time is required for one-time automations")
        try:
            from distr.core.workflow.scheduler import normalize_once_run_at_storage, parse_once_run_at_as_utc

            timezone_name = str(schedule.get("timezone") or "").strip()
            parsed = parse_once_run_at_as_utc(run_at, timezone_name)
            if not parsed:
                raise ValueError(f"Invalid run-at time: {run_at!r}")
            run_at = normalize_once_run_at_storage(run_at, timezone_name)
        except (ValueError, KeyError) as exc:
            raise AutomationStoreError(str(exc)) from exc
    interval_value = 15
    interval_unit = "minutes"
    if kind == "interval":
        try:
            interval_value = max(1, int(schedule.get("interval") or schedule.get("interval_value") or 15))
        except (TypeError, ValueError):
            if strict:
                raise AutomationStoreError("Interval must be a positive number") from None
            interval_value = 15
        interval_unit = str(schedule.get("interval_unit") or "minutes").strip().lower()
        if interval_unit.startswith("sec"):
            interval_unit = "seconds"
        else:
            interval_unit = "minutes"
        if strict and interval_unit == "seconds" and interval_value > 86400:
            raise AutomationStoreError("Interval cannot exceed 86400 seconds")
        if strict and interval_unit == "minutes" and interval_value > 1440:
            raise AutomationStoreError("Interval cannot exceed 1440 minutes")
    return {
        "kind": kind,
        "time": time_value,
        "run_at": run_at,
        "interval": interval_value,
        "interval_unit": interval_unit,
        "days": str(schedule.get("days") or schedule.get("schedule_days") or "1"),
        "month": str(schedule.get("month") or "1") if kind == "yearly" else "",
        "timezone": str(schedule.get("timezone") or ""),
        "ignored_occurrences": _normalize_ignored(schedule.get("ignored_occurrences")),
        **({"cron": cron_expr} if kind == "cron" else {}),
    }


def _normalize_ignored(values: Any) -> list[str]:
    from distr.core.automation.occurrences import normalize_ignored

    return normalize_ignored(values)


def compute_next_run(schedule: dict[str, Any]) -> datetime | None:
    # calendar: skip occurrences the user chose to ignore.
    from distr.core.automation.occurrences import skip_ignored

    try:
        return skip_ignored(_compute_next_run_raw(schedule), schedule)
    except Exception:
        return None


def _compute_next_run_raw(schedule: dict[str, Any]) -> datetime | None:
    try:
        from distr.core.workflow.scheduler import _next_run_from_cron, next_run_for_interval, schedule_to_cron

        if schedule.get("kind") == "interval":
            return next_run_for_interval(
                int(schedule.get("interval") or 15),
                str(schedule.get("interval_unit") or "minutes"),
                utc_now(),
                allow_current_window=True,
            )
        if schedule.get("kind") == "yearly":
            from distr.core.automation.schedule_cron import calendar_schedule_to_cron

            return _next_run_from_cron(calendar_schedule_to_cron(schedule), utc_now(), schedule.get("timezone"), allow_current_minute=True)
        if schedule.get("kind") == "cron":
            if not schedule.get("cron"):
                return None
            return _next_run_from_cron(schedule["cron"], utc_now(), schedule.get("timezone"), allow_current_minute=True)
        schedule_time = schedule.get("time")
        if schedule.get("kind") == "once":
            schedule_time = schedule.get("run_at")
        elif schedule.get("kind") == "interval":
            schedule_time = f"{schedule.get('interval')}:{schedule.get('interval_unit')}"
        cron = schedule_to_cron(
            schedule.get("kind"),
            schedule_time,
            schedule.get("timezone"),
            schedule.get("days"),
        )
        return _next_run_from_cron(cron or "", utc_now(), schedule.get("timezone"), allow_current_minute=True)
    except Exception:
        return None


def apply_schedule_to_row(row: Automation, schedule: dict[str, Any]) -> None:
    schedule = normalize_schedule(schedule, strict=True)
    row.schedule_enabled = (row.status or "active").strip().lower() == "active"
    row.schedule_preset = schedule["kind"]
    if schedule["kind"] == "once":
        row.schedule_time = schedule.get("run_at")
    elif schedule["kind"] == "interval":
        row.schedule_time = f"{schedule.get('interval')}:{schedule.get('interval_unit')}"
    elif schedule["kind"] == "cron":
        row.schedule_time = schedule.get("cron")
    else:
        row.schedule_time = schedule.get("time")
    row.schedule_days = schedule.get("days") or "1"
    row.schedule_timezone = schedule.get("timezone") or None
    row.schedule_config = json.dumps(schedule, ensure_ascii=False, default=str)
    row.next_run_at = compute_next_run(schedule) if row.schedule_enabled else None
    if row.schedule_enabled and row.next_run_at is None:
        raise AutomationStoreError("Schedule could not produce a next run time")


def schedule_dict_from_row(row: Automation) -> dict[str, Any]:
    stored = json_config(row.schedule_config)
    if stored:
        return normalize_schedule(stored)
    return normalize_schedule(
        {
            "kind": row.schedule_preset or "daily",
            "time": row.schedule_time or "09:00",
            "days": row.schedule_days or "1",
            "timezone": row.schedule_timezone or "",
        }
    )


def serialize_automation(row: Automation) -> dict[str, Any]:
    from distr.core.workflow.scheduler import once_run_at_for_datetime_local_input

    schedule = schedule_dict_from_row(row)
    run_at_display = schedule.get("run_at") or ""
    if schedule.get("kind") == "once" and run_at_display:
        run_at_display = once_run_at_for_datetime_local_input(run_at_display, schedule.get("timezone") or "")
    action_config = json_config(row.action_config)
    # Keep old clients working while exposing typed ownership directly.
    if row.board_id is not None:
        action_config["linked_board_id"] = int(row.board_id)
    if row.project_id is not None:
        action_config["linked_project_id"] = int(row.project_id)
    if row.thread_chat_id is not None:
        action_config["development_chat_id"] = int(row.thread_chat_id)
    if row.linked_workflow_id is not None:
        action_config["development_workflow_id"] = int(row.linked_workflow_id)
    from distr.core.automation.context_retention import normalize_retention_days

    context_retention_days = normalize_retention_days(action_config.get("context_retention_days"))
    return {
        "id": public_id(row.id),
        "record_id": row.id,
        "workflow_id": row.legacy_workflow_id,
        "step_id": None,
        "name": row.name or "Untitled Automation",
        "automation_type": row.automation_type or "scheduled_instruction",
        "preset_id": str(row.preset_id or "").strip(),
        "action_config": dict(action_config),
        "context_retention_days": context_retention_days,
        "linked_board_id": row.board_id,
        "linked_project_id": row.project_id,
        "thread_chat_id": row.thread_chat_id,
        "optional_workflow_id": row.linked_workflow_id,
        "status": row.status or "active",
        "instruction": (row.instruction or "") or "",
        "schedule": {
            "kind": schedule["kind"],
            "time": schedule.get("time") or "09:00",
            "run_at": run_at_display,
            "interval": schedule.get("interval") or 15,
            "interval_unit": schedule.get("interval_unit") or "minutes",
            "days": schedule.get("days") or "1",
            "month": schedule.get("month") or "",
            "timezone": schedule.get("timezone") or "",
            "ignored_occurrences": list(schedule.get("ignored_occurrences") or []),
            **({"cron": schedule.get("cron") or ""} if schedule["kind"] == "cron" else {}),
        },
        "created_at": iso(row.created_date),
        "updated_at": iso(row.modified_date),
        "last_run_at": iso(row.last_run_at),
        "next_run_at": iso(row.next_run_at),
        "run_health": "healthy",
        "health": "healthy",
        "is_workflow_attached": row.legacy_workflow_id is not None,
    }


def is_automation_workflow(workflow: AutoWorkflow | None) -> bool:
    if workflow is None:
        return False
    marker = json_config(workflow.context_rules)
    return (
        workflow.workflow_type == "scheduled"
        and str(marker.get("decisions_surface") or "").strip().lower() == AUTOMATION_SURFACE
    )


def _first_instruction_step(workflow: AutoWorkflow) -> AutoWorkflowStep | None:
    steps = sorted(list(workflow.steps or []), key=lambda s: s.position or 0)
    return steps[0] if steps else None


def serialize_legacy_workflow(workflow: AutoWorkflow) -> dict[str, Any]:
    """Serialize unmigrated automation workflow (fallback during transition)."""
    marker = json_config(workflow.context_rules)
    schedule = normalize_schedule(marker.get("schedule") if isinstance(marker.get("schedule"), dict) else {})
    step = _first_instruction_step(workflow)
    action_config = marker.get("action_config") if isinstance(marker.get("action_config"), dict) else {}
    from distr.core.workflow.scheduler import once_run_at_for_datetime_local_input

    run_at_display = schedule.get("run_at") or ""
    if schedule.get("kind") == "once" and run_at_display:
        run_at_display = once_run_at_for_datetime_local_input(run_at_display, schedule.get("timezone") or "")
    return {
        "id": legacy_public_id(workflow.id),
        "record_id": None,
        "workflow_id": workflow.id,
        "step_id": step.id if step else None,
        "name": workflow.name or "Untitled Automation",
        "automation_type": marker.get("automation_type") or "scheduled_instruction",
        "preset_id": str(marker.get("preset_id") or "").strip(),
        "action_config": dict(action_config),
        "status": workflow.status or "active",
        "instruction": (step.instruction if step else "") or "",
        "schedule": {
            "kind": schedule["kind"],
            "time": schedule.get("time") or "09:00",
            "run_at": run_at_display,
            "interval": schedule.get("interval") or 15,
            "interval_unit": schedule.get("interval_unit") or "minutes",
            "days": schedule.get("days") or "1",
            "timezone": schedule.get("timezone") or "",
        },
        "created_at": iso(workflow.created_date),
        "updated_at": iso(workflow.modified_date),
        "last_run_at": iso(workflow.last_run_at),
        "next_run_at": iso(workflow.next_run_at),
        "run_health": "healthy",
        "health": "healthy",
        "is_workflow_attached": True,
    }


def get_automation_row(public: str | int) -> Automation | None:
    kind, raw_id = parse_public_id(public)
    with get_session() as session:
        if kind == "auto":
            return session.query(Automation).filter(Automation.id == raw_id).first()
        return (
            session.query(Automation)
            .filter(Automation.legacy_workflow_id == raw_id)
            .first()
        )


def get_automation(public: str | int) -> dict[str, Any] | None:
    kind, raw_id = parse_public_id(public)
    with get_session() as session:
        if kind == "auto":
            row = session.query(Automation).filter(Automation.id == raw_id).first()
            if row:
                return serialize_automation(row)
        else:
            row = (
                session.query(Automation)
                .filter(Automation.legacy_workflow_id == raw_id)
                .first()
            )
            if row:
                return serialize_automation(row)
            workflow = session.query(AutoWorkflow).filter(AutoWorkflow.id == raw_id).first()
            if workflow and is_automation_workflow(workflow):
                return serialize_legacy_workflow(workflow)
    return None


def list_automations() -> list[dict[str, Any]]:
    with get_session() as session:
        rows = session.query(Automation).order_by(Automation.modified_date.desc()).all()
        if rows:
            return [serialize_automation(row) for row in rows]
        legacy = (
            session.query(AutoWorkflow)
            .filter(AutoWorkflow.workflow_type == "scheduled")
            .order_by(AutoWorkflow.modified_date.desc())
            .all()
        )
        return [serialize_legacy_workflow(row) for row in legacy if is_automation_workflow(row)]


def list_due_automations() -> list[dict[str, Any]]:
    now = utc_now()
    with get_session() as session:
        rows = (
            session.query(Automation)
            .filter(
                Automation.schedule_enabled == True,  # noqa: E712
                Automation.automation_type != "channel_intake",
                Automation.next_run_at.isnot(None),
                Automation.next_run_at <= now,
            )
            # Dispatch in actual chronological due order across once/daily/interval/cron.
            .order_by(Automation.next_run_at.asc(), Automation.id.asc())
            .all()
        )
        due: list[dict[str, Any]] = []
        active_statuses = (*ACTIVE_DEVELOPMENT_AUTOMATION_RUN_STATUSES, "dispatching")
        for row in rows:
            _sync_development_automation_runs(session, row.id)
            active = (
                session.query(AutomationRun)
                .filter(
                    AutomationRun.automation_id == row.id,
                    AutomationRun.status.in_(active_statuses),
                )
                .first()
            )
            if active:
                continue
            due.append(serialize_automation(row))
        if due:
            return due
        legacy_rows = (
            session.query(AutoWorkflow)
            .filter(
                AutoWorkflow.workflow_type == "scheduled",
                AutoWorkflow.schedule_enabled == True,  # noqa: E712
                AutoWorkflow.next_run_at.isnot(None),
                AutoWorkflow.next_run_at <= now,
            )
            .order_by(AutoWorkflow.schedule_time.asc(), AutoWorkflow.id.asc())
            .all()
        )
        for workflow in legacy_rows:
            if not is_automation_workflow(workflow):
                continue
            if session.query(Automation).filter(Automation.legacy_workflow_id == workflow.id).first():
                continue
            due.append(serialize_legacy_workflow(workflow))
        return due


def create_automation(
    *,
    name: str,
    automation_type: str,
    status: str,
    instruction: str,
    preset_id: str,
    schedule: dict[str, Any],
    action_config: dict[str, Any],
    board_id: int | None = None,
    project_id: int | None = None,
    thread_chat_id: int | None = None,
    linked_workflow_id: int | None = None,
) -> dict[str, Any]:
    schedule = normalize_schedule(schedule, strict=True)
    now = utc_now()
    with get_session() as session:
        row = Automation(
            name=name or "New Automation",
            description="DecisionsAI automation.",
            status=status or "active",
            automation_type=automation_type or "scheduled_instruction",
            preset_id=str(preset_id or "").strip(),
            instruction=instruction or "",
            action_config=json.dumps(action_config or {}, ensure_ascii=False, default=str),
            board_id=board_id,
            project_id=project_id,
            thread_chat_id=thread_chat_id,
            linked_workflow_id=linked_workflow_id,
            created_date=now,
            modified_date=now,
        )
        apply_schedule_to_row(row, schedule)
        if row.automation_type == "channel_intake":
            row.schedule_enabled = False
            row.next_run_at = None
        session.add(row)
        session.commit()
        session.refresh(row)
        notify_automation_data_changed()
        return serialize_automation(row)


def update_automation(public: str | int, **fields: Any) -> dict[str, Any]:
    kind, raw_id = parse_public_id(public)
    if kind != "auto":
        raise AutomationStoreError("Automation not found")
    with get_session() as session:
        db_row = session.query(Automation).filter(Automation.id == raw_id).first()
        if not db_row:
            raise AutomationStoreError("Automation not found")
        if "name" in fields and fields["name"] is not None:
            db_row.name = fields["name"] or db_row.name
        if "status" in fields and fields["status"] is not None:
            db_row.status = fields["status"] or db_row.status
        if "instruction" in fields and fields["instruction"] is not None:
            db_row.instruction = fields["instruction"] or ""
        if "preset_id" in fields and fields["preset_id"] is not None:
            db_row.preset_id = str(fields["preset_id"] or "").strip()
        if "action_config" in fields and isinstance(fields["action_config"], dict):
            db_row.action_config = json.dumps(fields["action_config"], ensure_ascii=False, default=str)
        if "automation_type" in fields and fields["automation_type"]:
            db_row.automation_type = fields["automation_type"]
        ownership_fields = {
            "linked_board_id": "board_id",
            "linked_project_id": "project_id",
            "thread_chat_id": "thread_chat_id",
            "optional_workflow_id": "linked_workflow_id",
        }
        for public_name, column_name in ownership_fields.items():
            if public_name in fields:
                value = fields[public_name]
                setattr(db_row, column_name, int(value) if value not in (None, "") else None)
        schedule = schedule_dict_from_row(db_row)
        if "schedule" in fields and isinstance(fields["schedule"], dict):
            incoming = dict(fields["schedule"])
            # calendar: a schedule edit that does not mention ignores keeps the existing ones.
            if "ignored_occurrences" not in incoming:
                incoming["ignored_occurrences"] = schedule.get("ignored_occurrences") or []
            schedule = normalize_schedule(incoming, strict=True)
        if "schedule" in fields or "status" in fields:
            apply_schedule_to_row(db_row, schedule)
        if db_row.automation_type == "channel_intake":
            db_row.schedule_enabled = False
            db_row.next_run_at = None
        db_row.modified_date = utc_now()
        session.commit()
        session.refresh(db_row)
        notify_automation_data_changed()
        return serialize_automation(db_row)


def delete_automation(public: str | int) -> bool:
    try:
        kind, raw_id = parse_public_id(public)
    except AutomationStoreError:
        return False
    if kind != "auto":
        return False
    thread_chat_id: int | None = None
    deleted_owned_thread = False
    with get_session() as session:
        db_row = session.query(Automation).filter(Automation.id == raw_id).first()
        if not db_row:
            return False
        thread_chat_id = int(db_row.thread_chat_id) if db_row.thread_chat_id else None
        session.delete(db_row)
        if thread_chat_id is not None:
            from distr.core.chat import cleanup_chat_dependencies
            from distr.core.db import Chat
            from distr.core.db.workflow import DevelopmentWorkItem

            owned_item = session.query(DevelopmentWorkItem).filter(
                DevelopmentWorkItem.chat_id == thread_chat_id,
                DevelopmentWorkItem.source_type == "automation",
                DevelopmentWorkItem.identity_key == f"source:automation:{public_id(int(db_row.id)).lower()}",
            ).first()
            if owned_item is None:
                thread_chat_id = None
            else:
                deleted_owned_thread = True

            if thread_chat_id is not None:
                cleanup_chat_dependencies(
                    session,
                    thread_chat_id,
                    delete_owned_ticket=False,
                    delete_owned_workflows=False,
                )
                session.query(Chat).filter(Chat.parent_id == thread_chat_id).delete(synchronize_session=False)
                root = session.get(Chat, thread_chat_id)
                if root is not None:
                    session.delete(root)
        session.commit()
    if deleted_owned_thread and thread_chat_id is not None:
        from distr.core.chat import remove_chat_transcript_audit_events

        remove_chat_transcript_audit_events(thread_chat_id)
    notify_automation_data_changed()
    return True


def delete_all_automations() -> dict[str, int]:
    """Delete every first-class and legacy automation definition."""
    with get_session() as session:
        automation_ids = [row[0] for row in session.query(Automation.id).all()]
        legacy_workflow_ids = [
            workflow.id
            for workflow in (
                session.query(AutoWorkflow)
                .filter(AutoWorkflow.workflow_type == "scheduled")
                .all()
            )
            if is_automation_workflow(workflow)
        ]

    deleted_automations = sum(
        1 for automation_id in automation_ids if delete_automation(public_id(automation_id))
    )
    deleted_legacy = 0
    if legacy_workflow_ids:
        from distr.core.workflow.service import delete_workflow

        deleted_legacy = sum(
            1 for workflow_id in legacy_workflow_ids if delete_workflow(workflow_id)
        )
    notify_automation_data_changed()
    return {
        "deleted": deleted_automations + deleted_legacy,
        "automations": deleted_automations,
        "legacy_workflows": deleted_legacy,
    }


def advance_automation_next_run(record_id: int) -> None:
    from distr.core.automation.scheduler_advance import advance_next_run_for_automation

    with get_session() as session:
        row = session.query(Automation).filter(Automation.id == int(record_id)).first()
        if not row:
            return
        advance_next_run_for_automation(row)
        row.modified_date = utc_now()
        session.commit()


def record_automation_run(
    *,
    automation: dict[str, Any],
    status: str,
    summary: str,
    event_ids: list[int] | None = None,
    manual: bool = False,
    prompt: str = "",
    chat_id: int | None = None,
    schedule_metadata: dict[str, Any] | None = None,
    execution_mode: str = "agent_chat_orchestrator",
    tool_result: dict[str, Any] | None = None,
) -> int | None:
    record_id = automation.get("record_id")
    now = utc_now()
    run_data = {
        "source_type": "automation",
        "source_label": "Automation",
        "execution_mode": execution_mode,
        "automation_id": automation.get("id"),
        "automation_name": automation.get("name"),
        "preset_id": automation.get("preset_id") or "",
        "instruction": automation.get("instruction"),
        "action_config": automation.get("action_config") or {},
        "manual": bool(manual),
        "message": summary,
        "summary": summary,
        "chat_id": chat_id,
        "is_workflow_attached": bool(automation.get("is_workflow_attached")),
        "orchestration_event_ids": event_ids or [],
        "prompt_preview": (prompt or "")[:1500],
        "invocation_context": (
            dict(automation.get("_invocation_context") or {})
            if isinstance(automation.get("_invocation_context"), dict)
            else {}
        ),
        **(schedule_metadata or {}),
    }
    if tool_result:
        run_data["tool_result"] = tool_result

    if record_id:
        with get_session() as session:
            run = AutomationRun(
                automation_id=int(record_id),
                status=status,
                started_at=now,
                completed_at=now if status in {"failed", "skipped", "completed"} else None,
                run_data=json.dumps(run_data, ensure_ascii=False, default=str),
            )
            session.add(run)
            if (execution_mode == "development_harness"
                    and status in ACTIVE_DEVELOPMENT_AUTOMATION_RUN_STATUSES
                    and run_data.get("development_workflow_id") is not None):
                # Acquire the writer transaction before observing linked completion:
                # a terminal workflow can finish before this history row is inserted.
                session.flush()
                sync_development_automation_run_results(session, (run,))
            auto_row = session.query(Automation).filter(Automation.id == int(record_id)).first()
            if auto_row:
                auto_row.last_run_at = now
                auto_row.modified_date = now
            session.commit()
            return run.id

    workflow_id = automation.get("workflow_id")
    if not workflow_id:
        return None
    with get_session() as session:
        run = AutoWorkflowRun(
            workflow_id=int(workflow_id),
            status=status,
            started_at=now,
            completed_at=now if status in {"failed", "skipped", "completed"} else None,
            current_step_id=automation.get("step_id"),
            run_data=json.dumps(run_data, ensure_ascii=False, default=str),
        )
        session.add(run)
        workflow = session.query(AutoWorkflow).filter(AutoWorkflow.id == int(workflow_id)).first()
        if workflow:
            workflow.last_run_at = now
            workflow.modified_date = now
        session.commit()
        return run.id


ACTIVE_DEVELOPMENT_AUTOMATION_RUN_STATUSES = ("running", "waiting", "dispatched", "initializing", "queued", "started")


def _sync_development_automation_runs(session, automation_id: int) -> None:
    """Project Development completion into Automation run history."""
    active_rows = (
        session.query(AutomationRun)
        .filter(
            AutomationRun.automation_id == int(automation_id),
            AutomationRun.status.in_(ACTIVE_DEVELOPMENT_AUTOMATION_RUN_STATUSES),
        )
        .all()
    )
    sync_development_automation_run_results(session, active_rows)


def sync_finished_workflow_automation_run(session, workflow_run: AutoWorkflowRun) -> None:
    """Publish the terminal result to its existing first-class Automation history."""
    data = json_config(workflow_run.run_data)
    if data.get("source_type") != "automation":
        return
    try:
        kind, record_id = parse_public_id(data.get("automation_id"))
    except AutomationStoreError:
        return
    if kind == "auto":
        _sync_development_automation_runs(session, record_id)


def sync_finished_development_automation_run(chat_id: int) -> int:
    """Project direct Development harness completion into any active AutomationRun for ``chat_id``."""
    try:
        target_chat_id = int(chat_id)
    except (TypeError, ValueError):
        return 0
    with get_session() as session:
        active_rows = (
            session.query(AutomationRun)
            .filter(AutomationRun.status.in_(ACTIVE_DEVELOPMENT_AUTOMATION_RUN_STATUSES))
            .all()
        )
        matching = [
            row for row in active_rows
            if str(json_config(row.run_data).get("chat_id") or "") == str(target_chat_id)
        ]
        if not matching:
            return 0
        synced = sync_development_automation_run_results(session, matching)
        if synced:
            session.commit()
        return synced


def sync_development_automation_run_results(session, active_rows) -> int:
    """Apply terminal results only to their linked Automation run rows."""
    terminal = {"completed", "failed", "cancelled", "stopped", "skipped", "blocked"}
    synced = 0
    for row in active_rows:
        data = json_config(row.run_data)
        if data.get("execution_mode") != "development_harness":
            continue
        next_status = ""
        summary = ""
        completed_at = None
        development_run_id = data.get("development_run_id")
        workflow_id = data.get("development_workflow_id")
        if workflow_id is not None and development_run_id is not None:
            try:
                linked = session.get(AutoWorkflowRun, int(development_run_id))
            except (TypeError, ValueError):
                linked = None
            if linked is not None and str(linked.workflow_id) == str(workflow_id):
                next_status = str(linked.status or "").lower()
                completed_at = linked.completed_at
                linked_data = json_config(linked.run_data)
                result = json_config(linked_data.get("result_packet"))
                summary = str(linked_data.get("summary") or linked_data.get("message") or result.get("summary") or "").strip()
                if next_status == "failed" and summary in {"", f"Workflow run {linked.id} finished with status: failed."}:
                    steps = json_config(linked_data.get("terminal_receipt")).get("steps_summary")
                    if isinstance(steps, list):
                        for step in reversed(steps):
                            if isinstance(step, dict) and step.get("status") == "failed":
                                detail = str(step.get("result") or "").strip()
                                if detail:
                                    from distr.core.secret_redaction import redact_stop_report

                                    summary = redact_stop_report(detail)
                                    break
        elif workflow_id is None and development_run_id and data.get("chat_id"):
            try:
                from distr.core.workflow.development_harness import development_execution_state

                execution = development_execution_state(int(data["chat_id"]))
            except Exception:
                execution = {}
            if str(execution.get("job_id") or "") == str(development_run_id or ""):
                next_status = str(execution.get("status") or "").lower()
                summary = str(execution.get("summary") or execution.get("error") or "").strip()
        # cli_harness finishes successful direct turns as completed_noop;
        # without this mapping, Automation history stays "running" forever
        # after a clean DB-load (seen on auto_14 re-run 434, 2026-11-02).
        if next_status in {"completed_noop", "success", "passed"}:
            next_status = "completed"
        if next_status not in terminal:
            continue
        row.status = "cancelled" if next_status == "stopped" else next_status
        row.completed_at = completed_at or utc_now()
        if summary:
            data["summary"] = summary
            data["message"] = summary
            row.run_data = json.dumps(data, ensure_ascii=False, default=str)
        synced += 1
    return synced


def list_automation_runs(public: str | int, *, limit: int = 50) -> list[dict[str, Any]]:
    automation = get_automation(public)
    if not automation:
        raise AutomationStoreError("Automation not found")
    runs: list[dict[str, Any]] = []
    record_id = automation.get("record_id")
    if record_id:
        with get_session() as session:
            _sync_development_automation_runs(session, int(record_id))
            session.flush()
            rows = (
                session.query(AutomationRun)
                .filter(AutomationRun.automation_id == int(record_id))
                .order_by(AutomationRun.started_at.desc())
                .limit(limit)
                .all()
            )
            for row in rows:
                data = json_config(row.run_data)
                runs.append(
                    {
                        "id": f"run_{row.id}",
                        "automation_run_id": row.id,
                        "automation_id": automation["id"],
                        "started_at": iso(row.started_at),
                        "completed_at": iso(row.completed_at),
                        "status": row.status,
                        "summary": (
                            data.get("message")
                            or data.get("summary")
                            or (data.get("result_packet") or {}).get("summary")
                            or "Automation run recorded."
                        ),
                        "orchestration_event_ids": data.get("orchestration_event_ids") or [],
                        "retry_count": int(data.get("retry_count") or 0),
                        "manual": bool(data.get("manual")),
                        "chat_id": data.get("chat_id"),
                        "execution_mode": data.get("execution_mode"),
                    }
                )
        return runs
    workflow_id = automation.get("workflow_id")
    if not workflow_id:
        return runs
    with get_session() as session:
        rows = (
            session.query(AutoWorkflowRun)
            .filter(AutoWorkflowRun.workflow_id == int(workflow_id))
            .order_by(AutoWorkflowRun.started_at.desc())
            .limit(limit)
            .all()
        )
        for row in rows:
            data = json_config(row.run_data)
            runs.append(
                {
                    "id": f"run_{row.id}",
                    "workflow_run_id": row.id,
                    "workflow_id": row.workflow_id,
                    "automation_id": automation["id"],
                    "started_at": iso(row.started_at),
                    "completed_at": iso(row.completed_at),
                    "status": row.status,
                    "summary": (
                        data.get("message")
                        or data.get("summary")
                        or (data.get("result_packet") or {}).get("summary")
                        or "Automation run recorded."
                    ),
                    "orchestration_event_ids": data.get("orchestration_event_ids") or [],
                    "retry_count": int(data.get("retry_count") or 0),
                    "manual": bool(data.get("manual")),
                    "chat_id": data.get("chat_id"),
                    "execution_mode": data.get("execution_mode"),
                }
            )
    return runs


def migrate_legacy_automation_workflows() -> int:
    """Copy legacy AutoWorkflow automations into automations table; disable legacy schedules."""
    migrated = 0
    with get_session() as session:
        candidates = (
            session.query(AutoWorkflow)
            .filter(AutoWorkflow.workflow_type == "scheduled")
            .order_by(AutoWorkflow.id.asc())
            .all()
        )
        for workflow in candidates:
            if not is_automation_workflow(workflow):
                continue
            existing = (
                session.query(Automation)
                .filter(Automation.legacy_workflow_id == workflow.id)
                .first()
            )
            if existing:
                if workflow.schedule_enabled:
                    workflow.schedule_enabled = False
                    workflow.next_run_at = None
                continue
            marker = json_config(workflow.context_rules)
            schedule = normalize_schedule(marker.get("schedule") if isinstance(marker.get("schedule"), dict) else {})
            action_config = marker.get("action_config") if isinstance(marker.get("action_config"), dict) else {}
            step = _first_instruction_step(workflow)
            now = utc_now()
            row = Automation(
                name=workflow.name or "Untitled Automation",
                description=workflow.description or "",
                status=workflow.status or "active",
                automation_type=marker.get("automation_type") or "scheduled_instruction",
                preset_id=str(marker.get("preset_id") or "").strip(),
                instruction=(step.instruction if step else "") or "",
                action_config=json.dumps(
                    action_config,
                    ensure_ascii=False,
                    default=str,
                ),
                board_id=action_config.get("linked_board_id"),
                project_id=action_config.get("linked_project_id"),
                thread_chat_id=action_config.get("development_chat_id"),
                linked_workflow_id=action_config.get("development_workflow_id"),
                schedule_enabled=bool(workflow.schedule_enabled),
                schedule_preset=workflow.schedule_preset,
                schedule_time=workflow.schedule_time,
                schedule_days=workflow.schedule_days,
                schedule_timezone=workflow.schedule_timezone,
                schedule_config=json.dumps(schedule, ensure_ascii=False, default=str),
                next_run_at=workflow.next_run_at,
                last_run_at=workflow.last_run_at,
                legacy_workflow_id=workflow.id,
                created_date=workflow.created_date or now,
                modified_date=workflow.modified_date or now,
            )
            session.add(row)
            workflow.schedule_enabled = False
            workflow.next_run_at = None
            workflow.modified_date = now
            migrated += 1
        session.commit()
    if migrated:
        logger.info("Migrated %d legacy automation workflow(s) to automations table", migrated)
    return migrated


def set_occurrence_ignored(public: str | int, occurrence: str, ignored: bool) -> dict[str, Any]:
    """calendar: ignore / un-ignore one occurrence and re-apply next_run_at."""
    from distr.core.automation.occurrences import IGNORABLE_KINDS, valid_key, with_ignored

    try:
        key = valid_key(occurrence)
    except ValueError as exc:
        raise AutomationStoreError(str(exc)) from exc
    kind, raw_id = parse_public_id(public)
    if kind != "auto":
        raise AutomationStoreError("Automation not found")
    with get_session() as session:
        db_row = session.query(Automation).filter(Automation.id == raw_id).first()
        if not db_row:
            raise AutomationStoreError("Automation not found")
        schedule = schedule_dict_from_row(db_row)
        if schedule.get("kind") not in IGNORABLE_KINDS:
            raise AutomationStoreError("Only daily, weekly, monthly or yearly occurrences can be ignored")
        apply_schedule_to_row(db_row, with_ignored(schedule, key, ignored))
        db_row.modified_date = utc_now()
        session.commit()
        session.refresh(db_row)
        notify_automation_data_changed()
        return serialize_automation(db_row)


def reconcile_stale_automation_runs(
    *,
    max_age_minutes: int = 120,
    now: datetime | None = None,
    session=None,
) -> list[int]:
    """Mark orphaned AutomationRun rows stuck in 'running' older than max_age_minutes as failed."""
    from contextlib import nullcontext
    from datetime import timedelta

    ref = now if now is not None else utc_now()
    cutoff = ref - timedelta(minutes=max(1, int(max_age_minutes)))
    reconciled: list[int] = []
    with (nullcontext(session) if session is not None else get_session()) as db:
        stuck = (
            db.query(AutomationRun)
            .filter(AutomationRun.status == "running")
            .all()
        )
        for row in stuck:
            started = row.started_at
            if started is None or started <= cutoff:
                row.status = "failed"
                row.completed_at = ref
                data = json_config(row.run_data)
                if not str(data.get("error") or data.get("summary") or "").strip():
                    data["error"] = "Marked failed by stale automation reconciliation (stuck in running)."
                    data["summary"] = data["error"]
                    data["message"] = data["error"]
                    row.run_data = json.dumps(data, ensure_ascii=False, default=str)
                reconciled.append(int(row.id))
        if reconciled and session is None:
            db.commit()
    return reconciled

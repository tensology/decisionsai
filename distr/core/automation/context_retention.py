"""Auto-prune old thread context and run history for automations."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any

from distr.core.db import Chat, ChatTurnEvent, get_session
from distr.core.db.automation import Automation, AutomationRun

logger = logging.getLogger(__name__)

DEFAULT_CONTEXT_RETENTION_DAYS = 5
_MAX_CONTEXT_RETENTION_DAYS = 365


def normalize_retention_days(value: Any) -> int | None:
    """Normalize a retention-days setting into a positive int or None (disabled)."""
    if value is None or isinstance(value, bool):
        return DEFAULT_CONTEXT_RETENTION_DAYS if value is True else None
    if isinstance(value, (int, float)):
        days = int(value)
        return min(days, _MAX_CONTEXT_RETENTION_DAYS) if days > 0 else None
    text = str(value).strip().lower()
    if not text or text in {"0", "false", "off", "none", "disabled", "no"}:
        return None
    if text in {"true", "on", "yes"}:
        return DEFAULT_CONTEXT_RETENTION_DAYS
    try:
        days = int(text)
    except ValueError:
        return None
    return min(days, _MAX_CONTEXT_RETENTION_DAYS) if days > 0 else None


def retention_days_for_automation(automation: dict[str, Any] | Any) -> int | None:
    """Read context_retention_days from a serialized automation dict or ORM row."""
    if isinstance(automation, dict):
        if "context_retention_days" in automation:
            return normalize_retention_days(automation.get("context_retention_days"))
        cfg = automation.get("action_config")
        if isinstance(cfg, dict):
            return normalize_retention_days(cfg.get("context_retention_days"))
        return None
    raw_cfg = getattr(automation, "action_config", None)
    if isinstance(raw_cfg, str) and raw_cfg.strip():
        try:
            parsed = json.loads(raw_cfg)
            if isinstance(parsed, dict):
                return normalize_retention_days(parsed.get("context_retention_days"))
        except Exception:
            return None
    if isinstance(raw_cfg, dict):
        return normalize_retention_days(raw_cfg.get("context_retention_days"))
    return None


def prune_automation_context(
    automation: dict[str, Any] | int,
    *,
    retention_days: int | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Delete thread messages, turn events, and finished runs older than retention_days."""
    empty = {"messages_deleted": 0, "turn_events_deleted": 0, "runs_deleted": 0}
    record_id: int | None = None
    thread_chat_id: int | None = None
    days = normalize_retention_days(retention_days) if retention_days is not None else None

    if isinstance(automation, int):
        record_id = automation
    elif isinstance(automation, dict):
        raw_record_id = automation.get("record_id")
        if raw_record_id is not None:
            try:
                record_id = int(raw_record_id)
            except (TypeError, ValueError):
                record_id = None
        raw_chat_id = automation.get("thread_chat_id")
        if not raw_chat_id and isinstance(automation.get("action_config"), dict):
            raw_chat_id = automation["action_config"].get("development_chat_id")
        if raw_chat_id is not None:
            try:
                val = int(raw_chat_id)
                thread_chat_id = val if val > 0 else None
            except (TypeError, ValueError):
                thread_chat_id = None
        if days is None:
            days = retention_days_for_automation(automation)

    with get_session() as session:
        if record_id is not None and (thread_chat_id is None or days is None):
            row = session.get(Automation, record_id)
            if row is not None:
                if thread_chat_id is None and row.thread_chat_id:
                    thread_chat_id = int(row.thread_chat_id)
                if days is None:
                    days = retention_days_for_automation(row)

        if not days:
            return empty

        cutoff = (now or datetime.utcnow()) - timedelta(days=days)
        messages_deleted = 0
        turn_events_deleted = 0
        runs_deleted = 0

        if thread_chat_id:
            old_turn_rows = (
                session.query(Chat.id)
                .filter(
                    Chat.parent_id == int(thread_chat_id),
                    Chat.created_date.isnot(None),
                    Chat.created_date < cutoff,
                )
                .all()
            )
            old_turn_ids = [int(r[0]) for r in old_turn_rows]
            if old_turn_ids:
                turn_events_deleted = (
                    session.query(ChatTurnEvent)
                    .filter(ChatTurnEvent.turn_id.in_(old_turn_ids))
                    .delete(synchronize_session=False)
                )
                messages_deleted = (
                    session.query(Chat)
                    .filter(Chat.id.in_(old_turn_ids))
                    .delete(synchronize_session=False)
                )
                root_chat = session.get(Chat, int(thread_chat_id))
                if root_chat is not None and root_chat.params:
                    try:
                        params = json.loads(root_chat.params) if isinstance(root_chat.params, str) else root_chat.params
                        if isinstance(params, dict):
                            dev = params.get("development")
                            if isinstance(dev, dict) and isinstance(dev.get("turn_routes"), dict):
                                pruned_keys = {str(tid) for tid in old_turn_ids}
                                changed = False
                                for key in list(dev["turn_routes"].keys()):
                                    if key in pruned_keys:
                                        dev["turn_routes"].pop(key, None)
                                        changed = True
                                if changed:
                                    root_chat.params = json.dumps(params, ensure_ascii=False, default=str)
                    except Exception:
                        logger.debug("Could not prune turn_routes for chat %s", thread_chat_id, exc_info=True)

        if record_id is not None:
            runs_deleted = (
                session.query(AutomationRun)
                .filter(
                    AutomationRun.automation_id == int(record_id),
                    AutomationRun.started_at.isnot(None),
                    AutomationRun.started_at < cutoff,
                    AutomationRun.status != "running",
                )
                .delete(synchronize_session=False)
            )

        if messages_deleted or turn_events_deleted or runs_deleted:
            session.commit()
            logger.info(
                "Pruned automation context (record_id=%s chat_id=%s days=%s): %s messages, %s turn events, %s runs",
                record_id,
                thread_chat_id,
                days,
                messages_deleted,
                turn_events_deleted,
                runs_deleted,
            )

        return {
            "messages_deleted": int(messages_deleted),
            "turn_events_deleted": int(turn_events_deleted),
            "runs_deleted": int(runs_deleted),
        }


def prune_stale_runtime_events(*, retention_days: int = 14, now: datetime | None = None) -> dict[str, int]:
    """Prune historical execution/orchestrator/turn event logs older than retention_days."""
    days = normalize_retention_days(retention_days) or 14
    ref = (now.replace(tzinfo=None) if now is not None else datetime.utcnow())
    cutoff = ref - timedelta(days=days)
    cutoff_iso = cutoff.strftime("%Y-%m-%d %H:%M:%S")
    deleted = {"project_execution_events": 0, "orchestrator_events": 0, "chat_turn_events": 0}
    from sqlalchemy import text

    with get_session() as session:
        for table, col in (
            ("project_execution_events", "created_at"),
            ("orchestrator_events", "created_at"),
            ("chat_turn_events", "created_date"),
        ):
            try:
                res = session.execute(
                    text(f"DELETE FROM {table} WHERE {col} < :cutoff"),
                    {"cutoff": cutoff_iso},
                )
                deleted[table] = int(res.rowcount or 0)
            except Exception:
                logger.debug("Could not prune %s", table, exc_info=True)
        session.commit()
    return deleted


def prune_all_automations(*, now: datetime | None = None) -> dict[str, int]:
    """Prune context for every automation with context_retention_days enabled."""
    totals = {"automations_pruned": 0, "messages_deleted": 0, "turn_events_deleted": 0, "runs_deleted": 0}
    with get_session() as session:
        rows = session.query(Automation.id, Automation.action_config).all()
    for record_id, raw_cfg in rows:
        days = None
        if isinstance(raw_cfg, str) and raw_cfg.strip():
            try:
                parsed = json.loads(raw_cfg)
                if isinstance(parsed, dict):
                    days = normalize_retention_days(parsed.get("context_retention_days"))
            except Exception:
                days = None
        if not days:
            continue
        res = prune_automation_context(int(record_id), retention_days=days, now=now)
        if res["messages_deleted"] or res["turn_events_deleted"] or res["runs_deleted"]:
            totals["automations_pruned"] += 1
            totals["messages_deleted"] += res["messages_deleted"]
            totals["turn_events_deleted"] += res["turn_events_deleted"]
            totals["runs_deleted"] += res["runs_deleted"]
    event_totals = prune_stale_runtime_events(now=now)
    totals.update(event_totals)
    return totals

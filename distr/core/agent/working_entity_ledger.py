"""Pinned per-chat Working Entity Ledger for cross-turn external mutation continuity.

Solves cross-turn entity amnesia (e.g. chats 7263-7267 where 3 Google Calendar events
were created and 56 seconds later "move them one day back" lost the event IDs,
drifted to the local calendar, and only moved 1 of 3).

Design:
- Maintains a bounded, thread-safe in-memory ledger keyed by ``chat_id`` (with
  optional contextvar ``current_chat_id`` so tool handlers do not need every
  caller signature changed).
- Optionally mirrors to ``Chat.params["working_entity_ledger"]`` when a DB
  session is available, without failing in isolated unit tests.
- Emits a compact ``[WORKING ENTITY LEDGER]`` block that ``select_messages_for_context``
  never evicts under tight token budgets.
- Provides ``verify_batch_coverage`` so partial multi-entity updates cannot be
  misreported as complete.
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime, timezone
import json
import threading
from typing import Any, Iterable, Sequence
import uuid

LEDGER_CONTEXT_PREFIX = "[WORKING ENTITY LEDGER]"
MAX_ENTITIES_PER_CHAT = 30

_CURRENT_CHAT_ID: ContextVar[int | None] = ContextVar("decisions_working_entity_chat_id", default=None)
_LOCK = threading.RLock()
_MEMORY_LEDGER: dict[int, list[dict[str, Any]]] = {}


def set_active_ledger_chat_id(chat_id: int | None):
    """Bind the active chat_id for tool calls in the current execution context."""
    val = int(chat_id) if chat_id is not None and int(chat_id) > 0 else None
    return _CURRENT_CHAT_ID.set(val)


def reset_active_ledger_chat_id(token: Any) -> None:
    try:
        _CURRENT_CHAT_ID.reset(token)
    except Exception:
        pass


def get_active_ledger_chat_id() -> int | None:
    return _CURRENT_CHAT_ID.get()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_item(
    item: dict[str, Any],
    *,
    provider: str,
    entity_type: str,
    action: str,
    batch_id: str,
    turn_id: str | None,
    now_iso: str,
    account: str = "",
    container: str = "",
) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    entity_id = str(item.get("entity_id") or item.get("event_id") or item.get("id") or "").strip()
    if not entity_id:
        return None
    summary = str(item.get("summary") or item.get("title") or item.get("name") or "").strip()[:160]
    start_time = item.get("start_time")
    end_time = item.get("end_time")
    if isinstance(start_time, datetime):
        start_time = start_time.isoformat()
    if isinstance(end_time, datetime):
        end_time = end_time.isoformat()
    norm_account = str(item.get("account") or account or "").strip().lower()
    norm_container = str(item.get("container") or item.get("calendar_id") or container or "").strip()
    return {
        "provider": str(provider or "unknown").strip().lower(),
        "account": norm_account,
        "container": norm_container,
        "entity_type": str(entity_type or "entity").strip().lower(),
        "entity_id": entity_id,
        "summary": summary,
        "start_time": str(start_time or "").strip(),
        "end_time": str(end_time or "").strip(),
        "action": str(action or "create").strip().lower(),
        "batch_id": batch_id,
        "turn_id": str(turn_id) if turn_id is not None else "",
        "updated_at": now_iso,
    }


def _entity_key(entry: dict[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(entry.get("provider") or ""),
        str(entry.get("account") or ""),
        str(entry.get("container") or ""),
        str(entry.get("entity_type") or ""),
        str(entry.get("entity_id") or ""),
    )


def _trim_preserving_active_batch(ordered: list[dict[str, Any]], max_entries: int = MAX_ENTITIES_PER_CHAT) -> list[dict[str, Any]]:
    """Bound ledger history without ever splitting or dropping items from the latest active batch."""
    if len(ordered) <= max_entries:
        return ordered
    latest_batch_id = ordered[-1].get("batch_id")
    if not latest_batch_id:
        return ordered[-max_entries:]
    active_batch = [e for e in ordered if e.get("batch_id") == latest_batch_id]
    older = [e for e in ordered if e.get("batch_id") != latest_batch_id]
    keep_older = max(0, max_entries - len(active_batch))
    return (older[-keep_older:] if keep_older > 0 else []) + active_batch


def record_entities(
    chat_id: int | None,
    *,
    provider: str,
    entity_type: str,
    items: Sequence[dict[str, Any]],
    action: str = "create",
    batch_id: str | None = None,
    turn_id: str | None = None,
    account: str = "",
    container: str = "",
) -> list[dict[str, Any]]:
    """Record one or more created/updated external entities for ``chat_id``."""
    cid = int(chat_id) if chat_id is not None and int(chat_id) > 0 else get_active_ledger_chat_id()
    if cid is None:
        return []
    now_iso = _utc_now_iso()
    bid = str(batch_id or uuid.uuid4().hex[:10])
    normalized: list[dict[str, Any]] = []
    for raw in items or ():
        entry = _normalize_item(
            raw,
            provider=provider,
            entity_type=entity_type,
            action=action,
            batch_id=bid,
            turn_id=turn_id,
            now_iso=now_iso,
            account=account,
            container=container,
        )
        if entry:
            normalized.append(entry)
    if not normalized:
        return []

    with _LOCK:
        existing = list(_MEMORY_LEDGER.get(cid, []))
        by_key = {_entity_key(e): e for e in existing}
        for entry in normalized:
            key = _entity_key(entry)
            prev = by_key.get(key)
            if prev:
                # Preserve prior summary/times when a partial update only changed one field.
                if not entry["summary"] and prev.get("summary"):
                    entry["summary"] = prev["summary"]
                if not entry["start_time"] and prev.get("start_time"):
                    entry["start_time"] = prev["start_time"]
                if not entry["end_time"] and prev.get("end_time"):
                    entry["end_time"] = prev["end_time"]
            by_key[key] = entry
        # Keep chronological order with most recently touched entries at the end, never splitting active batch.
        ordered = sorted(by_key.values(), key=lambda e: str(e.get("updated_at") or ""))
        _MEMORY_LEDGER[cid] = _trim_preserving_active_batch(ordered, MAX_ENTITIES_PER_CHAT)
        return list(normalized)


def get_recent_entities(
    chat_id: int | None,
    *,
    provider: str | None = None,
    entity_type: str | None = None,
    batch_id: str | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """Return recent entities for ``chat_id`` (newest batch/entries first)."""
    cid = int(chat_id) if chat_id is not None and int(chat_id) > 0 else get_active_ledger_chat_id()
    if cid is None:
        return []
    with _LOCK:
        rows = list(_MEMORY_LEDGER.get(cid, []))
    if provider:
        want_p = provider.strip().lower()
        rows = [r for r in rows if r.get("provider") == want_p]
    if entity_type:
        want_t = entity_type.strip().lower()
        rows = [r for r in rows if r.get("entity_type") == want_t]
    if batch_id:
        rows = [r for r in rows if r.get("batch_id") == batch_id]
    rows.reverse()
    return [dict(r) for r in rows[: max(1, int(limit))]]


def get_latest_batch(
    chat_id: int | None,
    *,
    provider: str | None = None,
    entity_type: str | None = None,
    account: str | None = None,
    container: str | None = None,
) -> list[dict[str, Any]]:
    """Return all entities belonging to the most recent mutation batch without truncating it."""
    cid = int(chat_id) if chat_id is not None and int(chat_id) > 0 else get_active_ledger_chat_id()
    if cid is None:
        return []
    with _LOCK:
        rows = list(_MEMORY_LEDGER.get(cid, []))
    if provider:
        want_p = provider.strip().lower()
        rows = [r for r in rows if r.get("provider") == want_p]
    if entity_type:
        want_t = entity_type.strip().lower()
        rows = [r for r in rows if r.get("entity_type") == want_t]
    if account:
        want_a = account.strip().lower()
        rows = [r for r in rows if str(r.get("account") or "").lower() == want_a]
    if container:
        want_c = container.strip()
        rows = [r for r in rows if str(r.get("container") or "") == want_c]
    if not rows:
        return []
    latest_batch_id = rows[-1].get("batch_id")
    if not latest_batch_id:
        return [dict(rows[-1])]
    return [dict(r) for r in rows if r.get("batch_id") == latest_batch_id]


def clear_ledger(chat_id: int | None = None) -> None:
    """Clear stored entities for one chat or all chats (used in tests/reset)."""
    with _LOCK:
        if chat_id is None:
            _MEMORY_LEDGER.clear()
        else:
            _MEMORY_LEDGER.pop(int(chat_id), None)


def format_pinned_entity_context(chat_id: int | None, *, limit: int = 15) -> str:
    """Build a compact pinned context block for LLM prompt injection."""
    entries = get_recent_entities(chat_id, limit=limit)
    if not entries:
        return ""
    latest_provider = entries[0]["provider"]
    latest_batch = get_latest_batch(chat_id, provider=latest_provider)
    lines = [
        f"{LEDGER_CONTEXT_PREFIX} Recently touched external entities (authoritative IDs and provider):",
        f"Active provider: {latest_provider} (latest batch has {len(latest_batch)} item(s); keep follow-ups on {latest_provider}, never switch providers).",
    ]
    for item in latest_batch[: max(1, int(limit))]:
        when = ""
        if item.get("start_time"):
            when = f" | {item['start_time']}"
            if item.get("end_time"):
                when += f" -> {item['end_time']}"
        summary = item.get("summary") or "(untitled)"
        scope_parts = [item["provider"]]
        if item.get("account"):
            scope_parts.append(item["account"])
        if item.get("container"):
            scope_parts.append(item["container"])
        scope_parts.append(item["entity_type"])
        lines.append(
            f"- [{':'.join(scope_parts)}] id={item['entity_id']} | {summary}{when}"
        )
    if len(latest_batch) > max(1, int(limit)):
        lines.append(
            f"(Showing {max(1, int(limit))} of {len(latest_batch)} items in batch {latest_batch[0].get('batch_id', '')}; full authorized target set is persisted in the ledger.)"
        )
    if len(latest_batch) > 1 and latest_provider == "google_calendar":
        lines.append(
            "When the user says 'them' or 'those events', update ALL items in this batch using action='update_calendar_events_batch'."
        )
    return "\n".join(lines)


def build_pinned_ledger_message(chat_id: int | None, *, limit: int = 15) -> dict[str, Any] | None:
    """Return a system message dict containing the ledger, or None when empty."""
    text = format_pinned_entity_context(chat_id, limit=limit)
    if not text:
        return None
    return {"role": "system", "content": text}


def verify_batch_coverage(
    expected_ids: Iterable[str],
    succeeded_ids: Iterable[str],
    failed_ids: Iterable[str] = (),
    unknown_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Verify whether a multi-entity mutation covered every requested target ID."""
    expected = [str(x).strip() for x in expected_ids if str(x or "").strip()]
    expected_set = list(dict.fromkeys(expected))
    succeeded_set = {str(x).strip() for x in succeeded_ids if str(x or "").strip()}
    failed_set = {str(x).strip() for x in failed_ids if str(x or "").strip()}
    unknown_set = {str(x).strip() for x in unknown_ids if str(x or "").strip()}
    missing = [
        eid for eid in expected_set
        if eid not in succeeded_set and eid not in failed_set and eid not in unknown_set
    ]
    confirmed_count = sum(1 for eid in expected_set if eid in succeeded_set)
    complete = (
        len(expected_set) > 0
        and confirmed_count == len(expected_set)
        and len(missing) == 0
        and len(failed_set) == 0
        and len(unknown_set) == 0
    )
    if complete:
        status = "complete"
    elif confirmed_count > 0:
        status = "partial"
    elif unknown_set:
        status = "unknown"
    else:
        status = "failed"
    return {
        "complete": complete,
        "status": status,
        "expected": len(expected_set),
        "requested": len(expected_set),
        "succeeded": confirmed_count,
        "confirmed": confirmed_count,
        "missing_ids": missing,
        "failed_ids": sorted(failed_set),
        "unknown_ids": sorted(unknown_set),
    }


def serialize_ledger(chat_id: int | None) -> str:
    """Serialize a chat's ledger to JSON for persistence in Chat.params."""
    return json.dumps(get_recent_entities(chat_id, limit=MAX_ENTITIES_PER_CHAT), ensure_ascii=False)


def hydrate_ledger(chat_id: int, raw_json_or_list: Any) -> int:
    """Restore a chat's ledger from persisted Chat.params JSON."""
    if not chat_id:
        return 0
    if isinstance(raw_json_or_list, str):
        try:
            data = json.loads(raw_json_or_list)
        except Exception:
            return 0
    elif isinstance(raw_json_or_list, list):
        data = raw_json_or_list
    else:
        return 0
    cleaned = [dict(row) for row in data if isinstance(row, dict) and row.get("entity_id")]
    if not cleaned:
        return 0
    with _LOCK:
        _MEMORY_LEDGER[int(chat_id)] = cleaned[-MAX_ENTITIES_PER_CHAT:]
    return len(cleaned)

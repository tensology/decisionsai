"""Input readers for the debug self-review.

Seven named sources, each normalized to the same event shape so the detectors do
not care where a line came from::

    {"source": <name>, "ts": <iso>, "ref": <path#Lnn | db:table:id>, "kind": <str>,
     "text": <str>, "fields": {...}}

Every reader is resilient: a missing file, an absent table or a malformed line
returns fewer events, never an exception. File readers use the source writers'
paths by default and accept a ``base`` override for a synthetic bundle. Readers
also accept injected ``rows``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from distr.core.log_retention import log_generations
from distr.core.mempalace.selfimprove import review_window as win

logger = logging.getLogger(__name__)

SOURCE_NAMES: tuple[str, ...] = (
    "decisions_log",
    "sessions",
    "lane_changes",
    "thread_timers",
    "proposals_outcomes",
    "remote_telegram_desktop",
    "job_progress",
)

MAX_TEXT = 600
MAX_EVENTS_PER_SOURCE = 4000


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def default_base() -> Path:
    return Path(os.environ.get("DECISIONS_DB_DIR") or (_home() / ".decisions"))


def _utc_bounds(window: tuple[datetime, datetime]) -> tuple[datetime, datetime]:
    start, end = window
    return (start.astimezone(timezone.utc).replace(tzinfo=None),
            end.astimezone(timezone.utc).replace(tzinfo=None))


def _event(source: str, ts: Any, ref: str, kind: str, text: str, **fields: Any) -> dict[str, Any]:
    parsed = win.parse_ts(ts)
    return {
        "source": source,
        "ts": parsed.isoformat() if parsed else None,
        "ref": ref,
        "kind": kind,
        "text": str(text or "")[:MAX_TEXT],
        "fields": fields,
    }


def _from_rows(source: str, window: tuple[Any, Any], rows: list[dict]) -> list[dict]:
    """Generic normalization for injected rows (tests and future collectors)."""
    out: list[dict] = []
    for r in rows:
        if not win.in_window(r.get("ts"), window):
            continue
        fields = {k: v for k, v in r.items() if k not in ("ts", "ref", "kind", "text", "source")}
        out.append(_event(source, r.get("ts"), r.get("ref") or "row", r.get("kind") or "event",
                          r.get("text") or "", **fields))
    return out


def _iter_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Stream log lines with their original numbers for evidence references."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for n, line in enumerate(fh, 1):
                yield n, line.rstrip("\n")
    except OSError:
        return


def _iter_jsonl(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    for n, line in _iter_lines(path):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield n, obj


def _iter_retained_lines(path: Path) -> Iterator[tuple[str, str]]:
    for generation in log_generations(path):
        for n, line in _iter_lines(generation):
            yield f"{generation}#L{n}", line


# ── 1. decisions.log ─────────────────────────────────────────────────────────

_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")


def _log_parts(line: str) -> tuple[str, str, str]:
    """Split ``2026-11-28 13:25:19,430 - logger - WARNING - message`` into (ts, level, text)."""
    head, _, rest = line.partition(" - ")
    # pipecat style: ``2026-11-28 13:25:59.331 | DEBUG | logger:fn:line - message``
    if " | " in head:
        parts = line.split(" | ", 2)
        if len(parts) == 3 and parts[1].strip().upper() in _LEVELS:
            return parts[0].strip(), parts[1].strip().upper(), parts[2].strip()
    name_or_level, _, message = rest.partition(" - ")
    level = name_or_level.strip().upper()
    if level in _LEVELS:
        return head.strip(), level, message.strip()
    level_field, separator, text = message.partition(" - ")
    level = level_field.strip().upper()
    if separator and level in _LEVELS:
        return head.strip(), level, text.strip()
    return head.strip(), "INFO", rest.strip()


def read_decisions_log(window: tuple[Any, Any], *, base: Path | None = None,
                      rows: list[dict] | None = None) -> list[dict]:
    if rows is not None:
        return _from_rows("decisions_log", window, rows)
    if base is None:
        from distr.core.paths import DB_DIR

        path = Path(DB_DIR) / "logs" / "decisions.log"
        if not any(generation.is_file() for generation in log_generations(path)):
            path = default_base() / "logs" / "decisions.log"
    else:
        path = base / "logs" / "decisions.log"
    out: list[dict] = []
    for ref, line in _iter_retained_lines(path):
        ts, level, text = _log_parts(line)
        if not win.in_window(ts, window) or not text:
            continue
        out.append(_event("decisions_log", ts, ref, level, text, level=level))
    return out


# ── 2. sessions (Decisions ledger and harness transcripts) ────────────────────

def read_sessions(window: tuple[Any, Any], *, base: Path | None = None,
                  rows: list[dict] | None = None) -> list[dict]:
    """Decisions ledger messages and dated turns from external harnesses."""
    if rows is not None:
        out = []
        for r in rows:
            if not win.in_window(r.get("ts"), window):
                continue
            out.append(_event("sessions", r.get("ts"), r.get("ref") or "row",
                              r.get("role") or r.get("kind") or "turn",
                              r.get("text") or "", harness=r.get("harness"), project=r.get("project"),
                              session=r.get("session"),
                              tool=r.get("tool"), is_error=bool(r.get("is_error"))))
        return out
    from distr.core.mempalace.selfimprove import sources

    out = _read_native_chat_turns(window)
    if len(out) >= MAX_EVENTS_PER_SOURCE:
        return out
    for name in sources.SOURCES:
        for path in sources.files(name):
            meta: dict[str, Any] = {}
            # Stream line by line so a multi-hundred-MB transcript never loads whole.
            for turns, _end, _nbytes in sources.iter_new(name, path, 0, meta):
                for turn in turns:
                    if not win.in_window(turn.get("ts"), window):
                        continue
                    out.append(_event("sessions", turn.get("ts"), turn.get("ref") or path,
                                      turn.get("role") or "turn", turn.get("text") or "",
                                      harness=turn.get("harness"), project=turn.get("project"),
                                      session=turn.get("session"),
                                      tool=turn.get("tool"), is_error=bool(turn.get("is_error"))))
                    if len(out) >= MAX_EVENTS_PER_SOURCE:
                        return out
    return out


def _read_native_chat_turns(window: tuple[Any, Any]) -> list[dict]:
    try:
        from distr.core.db import get_session
        from distr.core.db.orchestrator import OrchestratorEvent

        start, end = _utc_bounds(window)
        events: list[dict] = []
        seen: set[tuple[int, int, str, str]] = set()
        with get_session() as db:
            turns = (
                db.query(OrchestratorEvent.id, OrchestratorEvent.created_at, OrchestratorEvent.payload)
                .filter(
                    OrchestratorEvent.source == "chat",
                    OrchestratorEvent.event_type.in_(("worker_progress", "chat_message_added")),
                    OrchestratorEvent.status.in_(("user", "assistant")),
                    OrchestratorEvent.created_at >= start,
                    OrchestratorEvent.created_at < end,
                )
                .order_by(OrchestratorEvent.created_at, OrchestratorEvent.id)
                .yield_per(256)
            )
            for event_id, created_at, raw_payload in turns:
                try:
                    payload = json.loads(raw_payload or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                role = payload.get("role")
                chat_id = payload.get("chat_id")
                turn_id = payload.get("chat_row_id")
                text = payload.get("content_preview")
                if (role not in ("user", "assistant") or payload.get("subtype") != f"chat_{role}_message"
                        or not isinstance(chat_id, int) or not isinstance(text, str) or not text.strip()):
                    continue
                if isinstance(turn_id, int):
                    key = (chat_id, turn_id, role, text)
                    if key in seen:
                        continue
                    seen.add(key)
                timestamp = win.parse_ts(created_at, assume="utc")
                events.append(_event("sessions", timestamp, f"db:orchestrator_events:{event_id}",
                                     role, text, harness="decisions", session=str(chat_id)))
                if len(events) >= MAX_EVENTS_PER_SOURCE:
                    break
        return events
    except Exception:
        logger.debug("native chat ledger read failed", exc_info=True)
        return []


# ── 3. lane changes (DB, rows injectable) ────────────────────────────────────

def read_lane_changes(window: tuple[Any, Any], *, base: Path | None = None,
                      rows: list[dict] | None = None) -> list[dict]:
    if rows is None:
        rows = _db_rows_lane_changes(window)
    out = []
    for r in rows:
        ts = win.parse_ts(r.get("created_at") or r.get("ts"), assume="utc")
        if ts is None or not window[0] <= ts < window[1]:
            continue
        ticket = r.get("ticket_id")
        frm, to = r.get("from_lane"), r.get("to_lane")
        out.append(_event("lane_changes", ts, f"db:kanban_ticket_lane_history:{r.get('id')}", "lane",
                          f"ticket {ticket}: {frm or '-'} -> {to or '-'}",
                          ticket_id=ticket, from_lane=frm, to_lane=to, actor=r.get("actor"),
                          reason=r.get("reason"), lane_source=r.get("source")))
    return out


def _db_rows_lane_changes(window: tuple[Any, Any]) -> list[dict]:
    try:
        from distr.core.db import get_session
        from distr.core.db.kanban import KanbanTicketLaneHistory

        start, end = _utc_bounds(window)
        with get_session() as session:
            rows = (session.query(KanbanTicketLaneHistory)
                    .filter(KanbanTicketLaneHistory.created_at >= start, KanbanTicketLaneHistory.created_at < end)
                    .order_by(KanbanTicketLaneHistory.id.desc()).limit(2000).all())
            return [{"id": r.id, "ticket_id": r.ticket_id, "from_lane": r.from_lane, "to_lane": r.to_lane,
                     "actor": r.actor, "reason": r.reason, "source": r.source, "created_at": r.created_at}
                    for r in rows]
    except Exception:
        logger.debug("lane change read failed", exc_info=True)
        return []


# ── 4. thread timers (DB, rows injectable) ───────────────────────────────────

def read_thread_timers(window: tuple[Any, Any], *, base: Path | None = None,
                       rows: list[dict] | None = None) -> list[dict]:
    if rows is None:
        rows = _db_rows_thread_timers(window)
    out = []
    for r in rows:
        ts = win.parse_ts(r.get("started_at") or r.get("ts"), assume="utc")
        ended = win.parse_ts(r.get("ended_at"), assume="utc")
        running = bool(r.get("running"))
        if ts is None or ts >= window[1] or (ended is not None and ended <= window[0]):
            continue
        if not running and ended is None and ts < window[0]:
            continue
        seconds = int(r.get("seconds") or 0)
        table = "development_work_items" if running else "development_time_entries"
        out.append(_event("thread_timers", ts, f"db:{table}:{r.get('id')}", "timer",
                          f"thread {r.get('chat_id')}: {seconds}s ({r.get('source') or 'play'})",
                          chat_id=r.get("chat_id"), work_item_id=r.get("work_item_id"), ticket_id=r.get("ticket_id"),
                          seconds=seconds, timer_source=r.get("source"), running=running,
                          ended_at=ended.isoformat() if ended else None))
    return out


def _db_rows_thread_timers(window: tuple[Any, Any]) -> list[dict]:
    try:
        from distr.core.db import get_session
        from distr.core.db.workflow import DevelopmentTimeEntry, DevelopmentWorkItem

        start, end = _utc_bounds(window)
        with get_session() as session:
            rows = (session.query(DevelopmentTimeEntry, DevelopmentWorkItem.local_ticket_id)
                    .outerjoin(DevelopmentWorkItem, DevelopmentWorkItem.id == DevelopmentTimeEntry.work_item_id)
                    .filter(DevelopmentTimeEntry.started_at < end, DevelopmentTimeEntry.ended_at > start)
                    .order_by(DevelopmentTimeEntry.id.desc()).limit(2000).all())
            running = (session.query(DevelopmentWorkItem)
                       .filter(DevelopmentWorkItem.time_paused.is_(False), DevelopmentWorkItem.time_started_at < end)
                       .order_by(DevelopmentWorkItem.id.desc()).limit(2000).all())
            return [{"id": r.id, "chat_id": r.chat_id, "work_item_id": r.work_item_id, "ticket_id": ticket_id,
                     "started_at": r.started_at, "ended_at": r.ended_at, "seconds": r.seconds,
                     "source": r.source} for r, ticket_id in rows] + [
                {"id": item.id, "chat_id": item.chat_id, "work_item_id": item.id, "ticket_id": item.local_ticket_id,
                 "started_at": item.time_started_at, "source": "play", "running": True}
                for item in running
            ]
    except Exception:
        logger.debug("thread timer read failed", exc_info=True)
        return []


# ── 5. proposals and outcomes ────────────────────────────────────────────────

def _db_incoming_proposal_events(window: tuple[Any, Any]) -> list[dict]:
    from distr.core.db import (
        IncomingProposalDismissal, IncomingProposalRestoration, IncomingProposalSnapshot, get_session,
    )

    start, end = _utc_bounds(window)
    events = []
    try:
        with get_session() as session:
            for model, timestamp, kind in (
                (IncomingProposalSnapshot, IncomingProposalSnapshot.created_at, "proposal_captured"),
                (IncomingProposalDismissal, IncomingProposalDismissal.created_at, "proposal_dismissed"),
                (IncomingProposalRestoration, IncomingProposalRestoration.restored_at, "proposal_restored"),
            ):
                records = (session.query(model.key, timestamp)
                           .filter(timestamp >= start, timestamp < end)
                           .order_by(timestamp.desc(), model.key).limit(MAX_EVENTS_PER_SOURCE).all())
                for key, ts in records:
                    identity = hashlib.sha256(key.encode()).hexdigest()
                    events.append(_event(
                        "proposals_outcomes", ts.replace(tzinfo=timezone.utc), f"db:{model.__tablename__}:{identity}",
                        kind, kind.replace("_", " "), proposal_id=identity, surface="incoming",
                    ))
    except Exception:
        logger.debug("incoming proposal outcome read failed", exc_info=True)
    return events


def read_proposals_outcomes(window: tuple[Any, Any], *, base: Path | None = None,
                            rows: list[dict] | None = None) -> list[dict]:
    root = base or default_base()
    home_root = base or (_home() / ".decisions")
    out: list[dict] = []
    if rows is not None:
        for r in rows:
            ts = r.get("ts") or r.get("created")
            if win.in_window(ts, window):
                out.append(_event("proposals_outcomes", ts, r.get("ref") or "row",
                                  r.get("event") or r.get("kind") or "outcome", r.get("text") or "",
                                  **{k: v for k, v in r.items() if k not in ("ts", "created", "ref", "event",
                                                                            "kind", "text")}))
        return out
    audit = root / "logs" / "initiative_outcome_audit.jsonl"
    for n, obj in _iter_jsonl(audit):
        if not win.in_window(obj.get("ts"), window):
            continue
        out.append(_event("proposals_outcomes", obj.get("ts"), f"{audit}#L{n}",
                          str(obj.get("event") or "outcome"),
                          str(obj.get("body") or obj.get("status") or obj.get("event") or ""),
                          status=obj.get("status"), project=obj.get("project")))
    approvals = home_root / "logs" / "selfimprove-approvals.jsonl"
    for n, obj in _iter_jsonl(approvals):
        if win.in_window(obj.get("ts"), window):
            out.append(_event("proposals_outcomes", obj["ts"], f"{approvals}#L{n}",
                              str(obj.get("action") or "approval"),
                              str(obj.get("action") or ""), status=obj.get("status")))
    pending = home_root / "self-improve" / "pending"
    if pending.is_dir():
        for f in sorted(pending.glob("*.json")):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not win.in_window(rec.get("created"), window):
                continue
            out.append(_event("proposals_outcomes", rec.get("created"), str(f), str(rec.get("status") or "pending"),
                              str(rec.get("reason") or rec.get("scope") or ""),
                              risk=rec.get("risk"), target=rec.get("target"), proposal_id=rec.get("id")))
    return out + (_db_incoming_proposal_events(window) if base is None else [])


# ── 6. remote / Telegram / desktop interactions ──────────────────────────────

def read_remote_telegram_desktop(window: tuple[Any, Any], *, base: Path | None = None,
                                 rows: list[dict] | None = None) -> list[dict]:
    if rows is not None:
        return _from_rows("remote_telegram_desktop", window, rows)
    root = base or default_base()
    home_root = base or (_home() / ".decisions")
    out: list[dict] = []
    lifecycle = home_root / "logs" / "runtime_lifecycle.jsonl"
    for n, obj in _iter_jsonl(lifecycle):
        if not win.in_window(obj.get("ts"), window):
            continue
        out.append(_event("remote_telegram_desktop", obj.get("ts"), f"{lifecycle}#L{n}",
                          str(obj.get("event") or "lifecycle"),
                          str(obj.get("source") or obj.get("reason") or obj.get("event") or ""),
                          surface="desktop", pid=obj.get("pid")))
        if len(out) >= MAX_EVENTS_PER_SOURCE:
            break
    awareness = root / "desktop_awareness.json"
    try:
        snap = json.loads(awareness.read_text(encoding="utf-8"))
        if win.in_window(snap.get("captured_at"), window):
            out.append(_event("remote_telegram_desktop", snap.get("captured_at"), str(awareness),
                              "desktop_awareness", str(snap.get("line") or ""), surface="desktop",
                              app=snap.get("app")))
    except (OSError, ValueError):
        pass
    tg = home_root / "logs" / "telegram_websocket_detailed.log"
    for ref, line in _iter_retained_lines(tg):
        stamp = re.match(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d+)?", line)
        if not stamp or not win.in_window(stamp.group(), window):
            continue
        surface = "remote" if re.search(r"\bremote[_ -](?:control|agent|voice|app)\b", line, re.I) else "telegram"
        out.append(_event("remote_telegram_desktop", stamp.group(), ref, surface, line,
                          surface=surface))
        if len(out) >= MAX_EVENTS_PER_SOURCE:
            break
    return out


# ── 7. job_progress deliveries ───────────────────────────────────────────────

def read_job_progress(window: tuple[Any, Any], *, base: Path | None = None,
                      rows: list[dict] | None = None) -> list[dict]:
    if rows is not None:
        out = []
        for r in rows:
            ts = r.get("ts")
            if win.in_window(ts, window):
                out.append(_event("job_progress", ts, r.get("ref") or "row", r.get("kind") or "delivery",
                                  r.get("text") or "", route=r.get("route"), job=r.get("job"),
                                  state=r.get("state"), run=r.get("run"), operation=r.get("operation"),
                                  payload_digest=r.get("payload_digest"), is_error=r.get("state") == "failed"))
        return out
    root = base or default_base()
    path = root / "logs" / "job_progress.jsonl"
    out = []
    for n, obj in _iter_jsonl(path):
        if not win.in_window(obj.get("ts"), window):
            continue
        out.append(_event("job_progress", obj.get("ts"), f"{path}#L{n}", str(obj.get("kind") or "delivery"),
                          str(obj.get("text") or ""), route=obj.get("route"), job=obj.get("job"),
                          state=obj.get("state"), run=obj.get("run"), operation=obj.get("operation"),
                          payload_digest=obj.get("payload_digest"), is_error=obj.get("state") == "failed"))
        if len(out) >= MAX_EVENTS_PER_SOURCE:
            break
    return out


READERS: dict[str, Callable[..., list[dict]]] = {
    "decisions_log": read_decisions_log,
    "sessions": read_sessions,
    "lane_changes": read_lane_changes,
    "thread_timers": read_thread_timers,
    "proposals_outcomes": read_proposals_outcomes,
    "remote_telegram_desktop": read_remote_telegram_desktop,
    "job_progress": read_job_progress,
}


def collect(window: tuple[Any, Any], *, base: Path | None = None,
            rows: dict[str, list[dict]] | None = None) -> dict[str, list[dict]]:
    """Read every named source for ``window``; a failing source yields an empty list."""
    rows = rows or {}
    out: dict[str, list[dict]] = {}
    for name in SOURCE_NAMES:
        try:
            out[name] = READERS[name](window, base=base, rows=rows.get(name))
        except Exception:
            logger.debug("review source %s failed", name, exc_info=True)
            out[name] = []
    return out


def all_events(events: dict[str, list[dict]]) -> list[dict]:
    return [e for name in SOURCE_NAMES for e in events.get(name, [])]
